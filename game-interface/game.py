"""
AmpuTrain

Controls
    Up / W / Space     hop forward (over blocks)
    Down / S           duck and slide forward (under spikes)
    E / Right / Enter  leap and eat an apple
    Esc                quit

The character only moves when you act. Obstacles are spaced so each action leads
straight into the next one, and only the next obstacle is shown.

Install and run:
    pip install pygame
    python game.py

EMG control (see emg_input.py for the message format and cue protocol):
    python game.py --emg /dev/pts/N        orchestrator's pseudo-terminal (Linux)
    python game.py --emg tcp://host:port   TCP socket
    python game.py --emg COM5              serial port (pip install pyserial)
    python game.py --emg-sim               no hardware: hold 1 = E1, hold 2 = E2
    E1 only = hop, E2 only = duck, both = eat. The keyboard keeps working alongside.
"""
import math
import os
import random
import re

import pygame

import emg_input

# ----------------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------------
W, H = 800, 480
CEIL, FLOOR = 60, 420
GRAV, JUMP_V = 2200.0, -950.0
SCREEN_X = W / 2 - 22          # the player's fixed position on screen (centered)

# Every action has a fixed duration and distance; position is a closed-form
# function of time, so motion is smooth and stays in sync with obstacle spacing.
T_JUMP = 2 * -JUMP_V / GRAV
HOP_DIST = 400
T_SLIDE, SLIDE_DIST = 0.7, 310
BLOCK_GAP, SPIKE_GAP = 190, 125
BLOCK_W, BLOCK_H, SPIKE_W, SPIKE_TIP = 34, 52, 30, 56  # SPIKE_TIP: tip height above floor
APPLE_DRAW_SCALE = 0.7         # apple drawing size only; eating range is unchanged
T_EAT, EAT_DIST, EAT_AIR = 0.7, 240, 0                  # walk forward while eating; EAT_AIR > 0 adds a leap
MOUTH_H, HIT_U, APPLE_R = 0.58, 0.5, 14
MOUTH_Y = MOUTH_H * 72         # height of the mouth (and so the apples) above the floor; set from SPRITE_MOUTH_Y with sprites
APPLE_REQUIRED = True          # True: walking past an uneaten apple ends the game

# Custom character sprites. Put PNG frames in the assets folder, named
# <action>_<number>.png, for example idle_0.png, idle_1.png, jump_0.png ...
# Actions: idle, jump, duck, eat. Any action without files falls back to the
# drawn character. Draw every frame facing right, with the feet at the bottom
# edge of the image and the same canvas size for all frames.
ASSET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
SPRITE_ACTIONS = ("idle", "jump", "duck", "eat")
SPRITE_HEIGHT = 120         # on-screen height in pixels of the first idle frame (all frames use the same scale)
SPRITE_FACES_RIGHT = True      # set False if your frames are drawn facing left
SPRITE_FOOT_OFFSET = 7     # nudge the character down (+) or up (-) if its feet float or sink
# Which buzzers fire for each obstacle: (E1, E2). Matches the muscle that must be used.
CUE_CHANNELS = {"low": (1, 0), "high": (0, 1), "apple": (1, 1)}
BACKGROUND_FILE = "background.png"     # in the assets folder; if missing, the drawn tunnel is used
STALACTITE_FILE = "stalactite_1.png"     # ceiling obstacle, point facing down; if missing, a drawn spike is used
BG_FLOOR_FRAC = 0.829          # how far down the background image the floor starts (0-1), so it lines up with FLOOR
BG_PARALLAX = 0.25             # background scroll speed relative to the character (0 = fixed)
SPRITE_MOUTH_Y = 80          # how high above the floor the apples sit when using the eat sprites (match your character's mouth)
SLIDE_IN = 0.10               # seconds to go from standing to the lowest duck frame (before the spike arrives)
SLIDE_OUT = 0.12               # seconds spent standing back up at the end of a slide
JUMP_ANIM_EASE = 0.5           # jump frames run early: 1.0 = evenly over the jump, lower = pose changes sooner
IDLE_FPS = 3               # idle animation speed (frames per second)
SPRITE_KEY = {"idle": "idle", "jump": "jump", "slide": "duck", "crouch": "duck", "eat": "eat"}

# Colours
BG = (17, 17, 17)
WALL = (27, 27, 38)
BRICK = (42, 42, 58)
LIGHT = (245, 215, 110)
EDGE = (68, 68, 68)
BODY = (79, 209, 197)


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def lerp(a, b, t):
    return a + (b - a) * t


def smooth(u):
    return u * u * (3 - 2 * u)


def ease_hop(u):
    return 0.35 * u + 0.65 * smooth(u)


def ease_slide(u):
    return smooth(1 - (1 - u) * (1 - u))


def eat_air(u):
    return EAT_AIR * math.sin(math.pi * u)


def mouth_x(u):
    return EAT_DIST * smooth(u) + 44 - 2


def mouth_y(u):
    return MOUTH_Y + eat_air(u)


def mouth_open(u):
    if u < HIT_U:
        return smooth(min(u / HIT_U, 1))
    return max(0.0, 1 - (u - HIT_U) / 0.15)


def ellipse_points(cx, cy, rx, ry, rot=0.0, n=24):
    pts = []
    c, s = math.cos(rot), math.sin(rot)
    for i in range(n):
        a = 2 * math.pi * i / n
        x, y = rx * math.cos(a), ry * math.sin(a)
        pts.append((cx + x * c - y * s, cy + x * s + y * c))
    return pts


def blit_rotated(dest, img, pivot_in_img, pivot_on_screen, angle_cw_rad):
    """Rotate img about a pivot point and draw it so the pivot lands on screen."""
    rotated = pygame.transform.rotozoom(img, -math.degrees(angle_cw_rad), 1.0)
    vx = pivot_in_img[0] - img.get_width() / 2
    vy = pivot_in_img[1] - img.get_height() / 2
    c, s = math.cos(angle_cw_rad), math.sin(angle_cw_rad)
    rx, ry = vx * c - vy * s, vx * s + vy * c
    rect = rotated.get_rect(center=(pivot_on_screen[0] - rx, pivot_on_screen[1] - ry))
    dest.blit(rotated, rect)


def load_sprites(directory=None):
    """Load <action>_<n>.png frames into {action: [Surface, ...]}. Missing actions are left out."""
    directory = directory or ASSET_DIR
    sprites = {}
    if not os.path.isdir(directory):
        return sprites
    files = os.listdir(directory)
    for action in SPRITE_ACTIONS:
        pat = re.compile(rf"^{action}_?(\d+)\.png$", re.IGNORECASE)
        found = sorted((int(m.group(1)), f) for f in files for m in [pat.match(f)] if m)
        frames = []
        for _, name in found:
            try:
                img = pygame.image.load(os.path.join(directory, name)).convert_alpha()
            except pygame.error as e:
                print(f"Could not load sprite {name}: {e}")
                continue
            if not SPRITE_FACES_RIGHT:
                img = pygame.transform.flip(img, True, False)
            frames.append(img)
        if frames:
            sprites[action] = frames
    if sprites:
        ref = (sprites.get("idle") or next(iter(sprites.values())))[0]
        scale = SPRITE_HEIGHT / ref.get_height()
        for action, frames in sprites.items():
            sprites[action] = [
                pygame.transform.smoothscale(
                    f, (max(1, round(f.get_width() * scale)), max(1, round(f.get_height() * scale))))
                for f in frames]
    return sprites


def load_background(directory=None):
    """Return a 2W-wide strip (the image, then its mirror, so it tiles seamlessly) or None."""
    path = os.path.join(directory or ASSET_DIR, BACKGROUND_FILE)
    if not os.path.isfile(path):
        return None
    try:
        img = pygame.image.load(path).convert()
    except pygame.error as e:
        print(f"Could not load background: {e}")
        return None
    scale = max(W / img.get_width(), H / img.get_height())
    sw, sh = round(img.get_width() * scale), round(img.get_height() * scale)
    img = pygame.transform.smoothscale(img, (sw, sh))
    # crop so the image's floor lines up with FLOOR
    top = max(0, min(round(BG_FLOOR_FRAC * sh - FLOOR), sh - H))
    tile = pygame.Surface((W, H))
    tile.blit(img, (-(sw - W) // 2, -top))
    strip = pygame.Surface((2 * W, H))
    strip.blit(tile, (0, 0))
    strip.blit(pygame.transform.flip(tile, True, False), (W, 0))
    return strip


def load_stalactite(directory=None):
    """Return (surface, tip_x, tip_y) of the scaled stalactite, tip measured inside the surface, or None."""
    path = os.path.join(directory or ASSET_DIR, STALACTITE_FILE)
    if not os.path.isfile(path):
        return None
    try:
        img = pygame.image.load(path).convert_alpha()
    except pygame.error as e:
        print(f"Could not load stalactite: {e}")
        return None
    bounds = pygame.mask.from_surface(img, 40).get_bounding_rects()
    if not bounds:
        return None
    tip_row = bounds[0].unionall(bounds[1:]).bottom - 1
    xs = [x for x in range(img.get_width()) if img.get_at((x, tip_row))[3] > 40]
    tip_x = sum(xs) / len(xs)
    # scale so the tip lands on the spike tip with the flat top at the top of the screen
    scale = (FLOOR - SPIKE_TIP) / tip_row
    size = (max(1, round(img.get_width() * scale)), max(1, round(img.get_height() * scale)))
    return pygame.transform.smoothscale(img, size), tip_x * scale, tip_row * scale


def make_apple_surface():
    """Pre-render the apple once (supersampled, then scaled down for smooth edges)."""
    ss, size = 4, 64
    surf = pygame.Surface((size * ss, size * ss), pygame.SRCALPHA)
    cx = cy = size * ss / 2

    def P(x, y):
        return (cx + x * ss, cy + y * ss)

    red = (214, 47, 47)
    pygame.draw.circle(surf, red, P(-5, 1), (APPLE_R - 2) * ss)
    pygame.draw.circle(surf, red, P(5, 1), (APPLE_R - 2) * ss)
    pygame.draw.polygon(surf, red, [P(x, y) for x, y in ellipse_points(0, 3, APPLE_R, APPLE_R - 1)])
    pygame.draw.lines(surf, (107, 63, 29), False, [P(0, -8), P(1, -14), P(4, -17)], 3 * ss)
    pygame.draw.polygon(surf, (76, 175, 80), [P(x, y) for x, y in ellipse_points(7, -14, 6, 3, -0.5)])
    shine = pygame.Surface(surf.get_size(), pygame.SRCALPHA)
    pygame.draw.polygon(shine, (255, 255, 255, 115), [P(x, y) for x, y in ellipse_points(-7, -2, 2.5, 4, 0.4)])
    surf.blit(shine, (0, 0))
    return pygame.transform.smoothscale(surf, (size, size))


# ----------------------------------------------------------------------------
# Game
# ----------------------------------------------------------------------------
class Obstacle:
    def __init__(self, kind, x, y, w, h):
        self.kind, self.x, self.y, self.w, self.h = kind, x, y, w, h
        self.got = False


class Player:
    w, h_stand, h_duck = 44, 72, 36

    def __init__(self):
        self.reset()

    def reset(self):
        self.x = 0.0
        self.mode = "idle"      # idle, jump, slide, eat, crouch (stopped under a spike)
        self.t = 0.0
        self.start_x = 0.0
        self.air = 0.0
        self.vy = 0.0
        self.duck = 0.0
        self.land = 0.0
        self.land_v = 0.0
        self.lean = 0.0
        self.skip_in = False    # slide continuing from a crouch: skip the drop-down frames
        self.y = FLOOR - self.h_stand

    @property
    def h(self):
        return lerp(self.h_stand, self.h_duck, self.duck)


class Game:
    def __init__(self, emg=None):
        self.emg = emg                  # optional EMG input (see emg_input.py); the keyboard always works too
        pygame.init()
        pygame.display.set_caption("AmpuTrain")
        pygame.display.set_mode((W, H), pygame.RESIZABLE)
        self.screen = pygame.Surface((W, H)).convert()
        self.clock = pygame.time.Clock()
        self.font_s = pygame.font.SysFont("consolas,couriernew,monospace", 18)
        self.font_b = pygame.font.SysFont("consolas,couriernew,monospace", 16, bold=True)
        self.font_l = pygame.font.SysFont("consolas,couriernew,monospace", 36)
        self.apple_img = make_apple_surface()
        self.sprites = load_sprites()
        self.bg = load_background()
        self.stalactite = load_stalactite()
        if self.sprites.get("eat"):
            global MOUTH_Y
            MOUTH_Y = SPRITE_MOUTH_Y
        self.p = Player()
        self.state = "start"
        self.best = 0
        self.over_msg = "GAME OVER"
        self.reset()

    # -- state ---------------------------------------------------------------
    def reset(self):
        self.obstacles = []
        self.next_obs_x = 0.0
        self.cued = None                # the obstacle whose cue has been given
        self.score = 0
        self.apples = 0
        self.pops = []
        self.p.reset()

    def start_game(self):
        if self.state != "play":
            self.reset()
            self.state = "play"
            return True
        return False

    def game_over(self, msg):
        self.state = "over"
        self.over_msg = msg
        self.best = max(self.best, self.score)

    # -- actions -------------------------------------------------------------
    def do_jump(self):
        if self.start_game():
            return
        p = self.p
        if p.mode == "idle":
            p.mode, p.t, p.start_x = "jump", 0.0, p.x

    def do_duck(self):
        if self.start_game():
            return
        p = self.p
        if p.mode in ("idle", "crouch"):
            p.skip_in = p.mode == "crouch"
            p.mode, p.t, p.start_x = "slide", 0.0, p.x

    def do_eat(self):
        if self.start_game():
            return
        p = self.p
        if p.mode == "idle":
            p.mode, p.t, p.start_x = "eat", 0.0, p.x

    def handle_key(self, key):
        if key in (pygame.K_SPACE, pygame.K_UP, pygame.K_w):
            self.do_jump()
        elif key in (pygame.K_DOWN, pygame.K_s):
            self.do_duck()
        elif key in (pygame.K_e, pygame.K_RIGHT, pygame.K_RETURN, pygame.K_d):
            self.do_eat()

    def do_action(self, action):
        {"hop": self.do_jump, "duck": self.do_duck, "eat": self.do_eat}[action]()

    def cue_next_obstacle(self):
        """With EMG input: when the player is ready, give the next obstacle's cue once.
        The buzzers are asked to fire here and the on-screen cue appears at the same moment."""
        if self.p.mode not in ("idle", "crouch"):
            return
        i = self.next_index()
        if i < 0 or self.obstacles[i] is self.cued:
            return
        self.cued = self.obstacles[i]
        self.emg.send_cue(*CUE_CHANNELS[self.cued.kind])

    # -- world ---------------------------------------------------------------
    def hits(self, o, h, y):
        p = self.p
        px, pw, py, ph = p.x + 4, p.w - 8, y + 2, h - 4
        return px < o.x + o.w and px + pw > o.x and py < o.y + o.h and py + ph > o.y

    def generate(self):
        # Each obstacle is placed relative to where the player will stand after
        # handling the previous one, so every action leads into the next obstacle.
        p = self.p
        while self.next_obs_x < p.x + W + 300:
            r = random.random()
            if r < 1 / 3:
                self.obstacles.append(Obstacle("low", self.next_obs_x + BLOCK_GAP, FLOOR - BLOCK_H, BLOCK_W, BLOCK_H))
                self.next_obs_x += HOP_DIST
            elif r < 2 / 3:
                self.obstacles.append(Obstacle(
                    "apple",
                    self.next_obs_x + mouth_x(HIT_U) - APPLE_R,
                    FLOOR - mouth_y(HIT_U) - APPLE_R,
                    APPLE_R * 2, APPLE_R * 2))
                self.next_obs_x += EAT_DIST
            else:
                # spike tip sits SPIKE_TIP above the floor: hits a standing/hopping player,
                # clears a ducking one
                self.obstacles.append(Obstacle("high", self.next_obs_x + SPIKE_GAP, CEIL, SPIKE_W, (FLOOR - SPIKE_TIP) - CEIL))
                self.next_obs_x += SLIDE_DIST
        self.obstacles = [o for o in self.obstacles if o.x + o.w > p.x - SCREEN_X - 50]

    def next_index(self):
        p = self.p
        for i, o in enumerate(self.obstacles):
            if o.x + o.w > p.x + 4 and not (o.kind == "apple" and o.got):
                return i
        return -1

    def update(self, dt):
        if self.state != "play":
            return
        p = self.p

        if p.mode == "jump":
            p.t += dt
            tt = min(p.t, T_JUMP)
            p.x = p.start_x + HOP_DIST * ease_hop(tt / T_JUMP)
            p.air = -JUMP_V * tt - 0.5 * GRAV * tt * tt
            p.vy = JUMP_V + GRAV * tt
            if p.t >= T_JUMP:
                p.mode, p.air, p.vy, p.land = "idle", 0.0, 0.0, 1.0
        elif p.mode == "eat":
            p.t += dt
            u = min(p.t / T_EAT, 1.0)
            p.x = p.start_x + EAT_DIST * smooth(u)
            p.air = eat_air(u)
            # the open mouth eats any apple it reaches
            hx, hh = p.start_x + mouth_x(u), mouth_y(u)
            for o in self.obstacles:
                if (o.kind == "apple" and not o.got and
                        math.hypot(hx - (o.x + APPLE_R), (FLOOR - hh) - (o.y + APPLE_R)) < APPLE_R + 12):
                    o.got = True
                    self.apples += 1
                    self.pops.append((o.x + o.w / 2, o.y + o.h / 2, pygame.time.get_ticks()))
            if u >= 1:
                p.mode, p.air = "idle", 0.0
        elif p.mode == "slide":
            p.t += dt
            u = min(p.t / T_SLIDE, 1.0)
            p.x = p.start_x + SLIDE_DIST * ease_slide(u)
            if u >= 1:
                # stand up only if there's room; otherwise stay crouched under the obstacle
                blocked = any(self.hits(o, p.h_stand, FLOOR - p.h_stand) for o in self.obstacles)
                p.mode = "crouch" if blocked else "idle"

        # Body height eases toward crouched/standing
        duck_target = 1.0 if p.mode in ("slide", "crouch") else 0.0
        p.duck += (duck_target - p.duck) * (1 - math.exp(-dt * (22 if duck_target else 10)))
        # Landing squash is a damped spring
        p.land_v += (-180 * p.land - 16 * p.land_v) * dt
        p.land += p.land_v * dt
        eu = min(p.t / T_EAT, 1.0)
        if p.mode == "jump":
            lean_t = max(-1.0, min(1.0, p.vy / -JUMP_V)) * 0.12
        elif p.mode == "slide":
            lean_t = 0.08
        elif p.mode == "eat":
            lean_t = -0.08 * math.sin(math.pi * eu)
        else:
            lean_t = 0.0
        p.lean += (lean_t - p.lean) * (1 - math.exp(-dt * 12))
        p.y = FLOOR - p.air - p.h

        self.generate()
        if self.emg:
            self.cue_next_obstacle()
        self.score = max(self.score, int(p.x // 10))

        for o in self.obstacles:
            if o.kind == "apple":
                if APPLE_REQUIRED and not o.got and p.x + 4 > o.x + o.w:
                    self.game_over("MISSED AN APPLE")
                    break
            elif self.hits(o, p.h, p.y):
                self.game_over("GAME OVER")
                break

    # -- drawing -------------------------------------------------------------
    def sprite_frame(self):
        """Current animation frame for the player's mode, or None to use the drawn character."""
        p = self.p
        frames = self.sprites.get(SPRITE_KEY[p.mode])
        if not frames:
            return None
        n = len(frames)
        if p.mode == "idle":
            i = int(pygame.time.get_ticks() / 1000 * IDLE_FPS) % n
        elif p.mode == "crouch":
            i = n - 1                      # hold the last duck frame while stuck under a spike
        elif p.mode == "slide":
            # drop into the lowest frame quickly (the spike arrives early in the slide),
            # hold it, then stand back up at the end
            if p.t < SLIDE_IN and not p.skip_in:
                i = min(int(p.t / SLIDE_IN * n), n - 1)
            elif p.t > T_SLIDE - SLIDE_OUT:
                v = min((p.t - (T_SLIDE - SLIDE_OUT)) / SLIDE_OUT, 1.0)
                i = n - 1 - min(int(v * n), n - 1)
            else:
                i = n - 1
        elif p.mode == "jump":
            # the jump rises fast, so run the frames early to match the height
            w = min(p.t / T_JUMP, 1.0) ** JUMP_ANIM_EASE
            i = min(int(w * n), n - 1)
        else:
            dur = {"jump": T_JUMP, "slide": T_SLIDE, "eat": T_EAT}[p.mode]
            i = min(int(min(p.t / dur, 1.0) * n), n - 1)
        return frames[i]

    def draw_player(self):
        p, scr = self.p, self.screen
        h = p.h
        sy = 1.0
        if p.mode == "eat":
            sy += 0.08 * math.sin(math.pi * min(p.t / T_EAT, 1.0))
        if p.mode == "jump":
            sy += min(abs(p.vy) / -JUMP_V, 1.0) * 0.12
        sy -= p.land * 0.2
        sx = 1 / sy + p.duck * 0.25

        feet_y = FLOOR - p.air
        # shadow
        sh = 1 - min(p.air / 220, 1.0) * 0.5
        rx, ry = max(1, p.w * 0.7 * sh * sx), max(1, 4 * sh)
        shadow = pygame.Surface((int(rx * 2) + 2, int(ry * 2) + 2), pygame.SRCALPHA)
        pygame.draw.ellipse(shadow, (0, 0, 0, 90), shadow.get_rect())
        scr.blit(shadow, shadow.get_rect(center=(SCREEN_X + p.w / 2, FLOOR + 3)))

        frame = self.sprite_frame()
        if frame is not None:
            scr.blit(frame, frame.get_rect(midbottom=(SCREEN_X + p.w / 2, feet_y + SPRITE_FOOT_OFFSET)))
            return

        # draw the character at 3x onto a transparent surface, pivot at the feet
        ss, cw, ch, piv_y = 3, 140, 160, 140
        surf = pygame.Surface((cw * ss, ch * ss), pygame.SRCALPHA)

        def X(x):
            return (cw / 2 + x) * ss

        def Y(y):
            return (piv_y + y) * ss

        pygame.draw.rect(surf, BODY, pygame.Rect(X(-p.w / 2), Y(-h), p.w * ss, h * ss), border_radius=13 * ss)
        k = h / p.h_stand
        ey = -h + 18 * k + 3
        pygame.draw.circle(surf, (255, 255, 255), (X(p.w / 2 - 11), Y(ey)), 6.5 * ss)
        pygame.draw.circle(surf, (0, 0, 0), (X(p.w / 2 - 8.5), Y(ey)), 3 * ss)
        # mouth: small line normally, opens wide near the apple, then chomps shut
        op = mouth_open(min(p.t / T_EAT, 1.0)) if p.mode == "eat" else 0.0
        my = -h * MOUTH_H
        pygame.draw.polygon(surf, (58, 15, 26), [(X(x), Y(y)) for x, y in
                            ellipse_points(p.w / 2 - 2, my, 3 + op * 8, 1.5 + op * 9)])
        if op > 0.5:
            pygame.draw.polygon(surf, (232, 115, 127), [(X(x), Y(y)) for x, y in
                                ellipse_points(p.w / 2 - 2, my + 4 * op, 2 + op * 4, 2 + op * 2)])

        scaled = pygame.transform.smoothscale(surf, (max(1, round(cw * sx)), max(1, round(ch * sy))))
        pivot = (scaled.get_width() / 2, piv_y * sy)
        blit_rotated(scr, scaled, pivot, (SCREEN_X + p.w / 2, feet_y), p.lean)

    def draw_apple(self, o, cam):
        now = pygame.time.get_ticks()
        bob = math.sin(now / 250 + o.x) * 2
        sway = math.sin(now / 500 + o.x) * 0.12
        cx = o.x - cam + o.w / 2
        cy = o.y + o.h / 2 + bob
        rotated = pygame.transform.rotozoom(self.apple_img, -math.degrees(sway), APPLE_DRAW_SCALE)
        self.screen.blit(rotated, rotated.get_rect(center=(cx, cy)))

    def draw(self):
        scr, p = self.screen, self.p
        cam = p.x - SCREEN_X
        scr.fill(BG)
        pygame.draw.rect(scr, WALL, (0, 0, W, CEIL))
        pygame.draw.rect(scr, WALL, (0, FLOOR, W, H - FLOOR))

        # brick marks and tunnel lights scroll with the camera
        step = 80
        off = cam % step
        x = -off
        while x < W:
            pygame.draw.rect(scr, BRICK, (x, 0, 4, CEIL))
            pygame.draw.rect(scr, BRICK, (x, FLOOR, 4, H - FLOOR))
            pygame.draw.rect(scr, BRICK, (x + 40, CEIL - 6, 20, 3))
            pygame.draw.rect(scr, BRICK, (x + 40, FLOOR + 3, 20, 3))
            x += step
        lstep = 200
        x = -((cam * 0.7) % lstep)
        while x < W:
            pygame.draw.rect(scr, LIGHT, (x + 90, CEIL, 20, 4))
            x += lstep
        pygame.draw.rect(scr, EDGE, (0, CEIL - 2, W, 2))
        pygame.draw.rect(scr, EDGE, (0, FLOOR, W, 2))
        if self.bg:
            off = int(cam * BG_PARALLAX) % (2 * W)
            scr.blit(self.bg, (-off, 0))
            scr.blit(self.bg, (2 * W - off, 0))

        # only show obstacles up to the next one
        nxt = self.next_index()
        for i, o in enumerate(self.obstacles):
            if nxt >= 0 and i > nxt:
                break
            sx = o.x - cam
            if sx > W or sx + o.w < 0:
                continue
            if o.kind == "apple":
                if not o.got:
                    self.draw_apple(o, cam)
            elif o.kind == "low":
                pygame.draw.rect(scr, (217, 83, 79), (sx, o.y, o.w, o.h))
                pygame.draw.rect(scr, (166, 58, 55), (sx, o.y, o.w, 6))
            elif self.stalactite:
                img, tip_x, tip_y = self.stalactite
                scr.blit(img, (sx + o.w / 2 - tip_x, o.y + o.h - tip_y))
            else:
                pygame.draw.polygon(scr, (124, 138, 165),
                                    [(sx, o.y), (sx + o.w, o.y), (sx + o.w / 2, o.y + o.h)])

        self.draw_player()

        # "+1" pop when an apple is eaten
        now = pygame.time.get_ticks()
        self.pops = [q for q in self.pops if now - q[2] < 600]
        for wx, wy, born in self.pops:
            a = (now - born) / 600
            px = wx - cam
            layer = pygame.Surface((100, 100), pygame.SRCALPHA)
            pygame.draw.circle(layer, (255, 107, 107), (50, 50), int(12 + a * 22), 3)
            layer.set_alpha(int(255 * (1 - a)))
            scr.blit(layer, layer.get_rect(center=(px, wy)))
            txt = self.font_s.render("+1", True, (255, 107, 107))
            txt.set_alpha(int(255 * (1 - a)))
            scr.blit(txt, txt.get_rect(center=(px, wy - 18 - a * 24)))

        # cue: which key to press for the next obstacle
        if self.state == "play" and nxt >= 0 and (self.emg is None or self.obstacles[nxt] is self.cued):
            o = self.obstacles[nxt]
            label, act, col = {
                "low": ("UP / W / SPACE", "HOP", (217, 83, 79)),
                "high": ("DOWN / S", "SLIDE", (124, 138, 165)),
                "apple": ("E / RIGHT / ENTER", "EAT", (214, 47, 47)),
            }[o.kind]
            tw = self.font_b.size(label)[0] + 20
            aw = self.font_b.size(act)[0] + 20
            x0 = W / 2 - (tw + aw + 8) / 2
            y0 = 13
            pygame.draw.rect(scr, (238, 238, 238), (x0, y0, tw, 32), border_radius=7)
            t1 = self.font_b.render(label, True, (34, 34, 34))
            scr.blit(t1, t1.get_rect(center=(x0 + tw / 2, y0 + 16)))
            pygame.draw.rect(scr, col, (x0 + tw + 8, y0, aw, 32), border_radius=7)
            t2 = self.font_b.render(act, True, (255, 255, 255))
            scr.blit(t2, t2.get_rect(center=(x0 + tw + 8 + aw / 2, y0 + 16)))

        # HUD
        hud = self.font_s.render(f"Distance {self.score}   Apples {self.apples}", True, (238, 238, 238))
        scr.blit(hud, (16, 30 - hud.get_height() * 0.75))
        best = self.font_s.render(f"Best {self.best}", True, (238, 238, 238))
        scr.blit(best, (W - 16 - best.get_width(), 30 - best.get_height() * 0.75))

        if self.emg:
            # live view of the two muscle sensors, bottom left
            e1, e2 = self.emg.current()
            for k, (label, on) in enumerate((("E1", e1), ("E2", e2))):
                cx = 26 + k * 52
                pygame.draw.circle(scr, (79, 209, 197) if on else (70, 70, 70), (cx, H - 24), 8)
                lab = self.font_s.render(label, True, (238, 238, 238))
                scr.blit(lab, (cx + 13, H - 24 - lab.get_height() // 2))
            if not self.emg.connected:
                warn = self.font_s.render("EMG: no connection", True, (255, 107, 107))
                scr.blit(warn, (130, H - 24 - warn.get_height() // 2))

        def centered(font, text, y, color=(238, 238, 238)):
            surf = font.render(text, True, color)
            scr.blit(surf, surf.get_rect(center=(W / 2, y)))

        if self.state == "start":
            centered(self.font_l, "AmpuTrain", 200)
            centered(self.font_s, "Up: hop over blocks   Down: slide under spikes   E: eat apples", 240)
            centered(self.font_s, "Take your time. Press Up or Down to start", 275)
        elif self.state == "over":
            shade = pygame.Surface((W, FLOOR - CEIL), pygame.SRCALPHA)
            shade.fill((0, 0, 0, 140))
            scr.blit(shade, (0, CEIL))
            centered(self.font_l, self.over_msg, 215, (255, 255, 255))
            centered(self.font_s, f"Distance {self.score}  -  press Up or Down to retry", 255, (255, 255, 255))

    def present(self):
        window = pygame.display.get_surface()
        viewport = self.screen.get_rect().fit(window.get_rect())
        frame = self.screen
        if viewport.size != frame.get_size():
            frame = pygame.transform.smoothscale(frame, viewport.size)
        if viewport != window.get_rect():
            window.fill((0, 0, 0))
        window.blit(frame, viewport)
        pygame.display.flip()

    # -- main loop -----------------------------------------------------------
    def run(self):
        running = True
        while running:
            dt = min(0.033, self.clock.tick(60) / 1000)
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.KEYDOWN:
                    if event.key == pygame.K_ESCAPE:
                        running = False
                    else:
                        self.handle_key(event.key)
            if self.emg:
                if self.emg.simulated:
                    keys = pygame.key.get_pressed()
                    self.emg.feed(keys[pygame.K_1], keys[pygame.K_2])
                for action in self.emg.poll():
                    self.do_action(action)
            self.update(dt)
            self.draw()
            self.present()
        if self.emg:
            self.emg.stop()
        pygame.quit()


def main():
    import argparse
    ap = argparse.ArgumentParser(description="AmpuTrain")
    ap.add_argument("--emg", metavar="SOURCE",
                    help="EMG source: /dev/pts/N, tcp://host:port, or a serial port such as COM5")
    ap.add_argument("--emg-sim", action="store_true",
                    help="simulate EMG with the keyboard: hold 1 for E1 and 2 for E2")
    ap.add_argument("--baud", type=int, default=emg_input.DEFAULT_BAUD,
                    help="baud rate for a real serial port")
    args = ap.parse_args()
    emg = None
    if args.emg_sim:
        emg = emg_input.SimulatedEmg()
    elif args.emg:
        emg = emg_input.EmgInput(emg_input.make_transport(args.emg, args.baud))
        emg.start()
    Game(emg=emg).run()


if __name__ == "__main__":
    main()
