#!/usr/bin/env python3
"""
Draggable/resizable green box overlay that OCRs the "+<number>" delta inside
it — e.g. "+538,683" from a "Combat Power Change" popup (see +delata_ocr.png:
bold white text with a black outline on a dark green/olive panel).

Position the box over the number, and it's continuously screenshotted,
preprocessed (upscaled + grayscaled), and OCR'd with Tesseract. Whenever a
"+<digits>" match appears, the control window shows it in its status and
recent activity list; a beep fires once per new value (not every frame the
popup happens to still be on screen). The OCR loop runs on its own background
thread, back-to-back
with no artificial delay between reads, so detection latency is bounded only
by how fast screen-capture + Tesseract actually are (~150ms/read) instead of
also waiting out a fixed poll interval on top of that.

Press F9 (global — works even while the game has focus) to start spamming
Enter + left-click. It keeps spamming until the box detects a "+<number>",
at which point it beeps once and stops spamming on its own — press F9 again
to resume.

Press F11 to record a microphone message. Press F11 again to save it.
The saved message replaces the detection beep. Repeat to replace the message.
F12 deletes the saved message and restores the beep.
F10 mutes both the message and the beep. Recording requires Windows.

Press F7 to auto-locate the "Combat Power Change" panel: screenshots the
desktop, finds the panel via template matching against
assets/reference/combat_power_label.png, snaps the box onto the number field
beneath it, and moves the cursor onto the "Reset x1" button — no manual
dragging or aiming needed. For now this only recognizes that one specific
reset dialog (the template is a crop of its exact label) — it won't find
any other popup/reset screen.

Requirements:
    pip install pillow pytesseract mss keyboard pydirectinput opencv-python numpy
Tesseract OCR engine:
    - Windows : https://github.com/UB-Mannheim/tesseract/wiki
    - macOS   : brew install tesseract
    - Linux   : sudo apt install tesseract-ocr
"""

# PyInstaller starts spawned capture helpers through this entry point. This must
# run before normal imports so a helper never builds the Tk application.
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()

import io
import os
import re
import sys
import time
import difflib
import hashlib
import json
import math
import random
import queue
import platform
import wave
import threading
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from pathlib import Path

# ── DPI awareness (Windows) ──────────────────────────────────────────────────
# Must be set before any window/screen API runs (Tk included), so every
# screen-coordinate value in this app agrees on physical pixels: mss
# screenshots, pydirectinput's cursor moves (which read GetSystemMetrics),
# and Tk's own window geometry. A DPI-unaware process gets a scaled/
# virtualized view of the screen from Windows for GetSystemMetrics, while mss
# still captures true physical pixels regardless — so on any display running
# above 100% scaling, a screenshot-based coordinate and a cursor move to that
# same coordinate silently disagree, showing up as the cursor landing
# consistently off to one side of wherever auto-locate aims it.
if platform.system() == "Windows":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

from recorded_alert import RecordedAlert
from discord_alerts import DiscordNotifier, bind_foreground_target, target_is_current

try:
    import mss              # screen capture — ~2x faster and far more consistent than pyautogui.screenshot
    import pytesseract
    import numpy as np
    from PIL import Image, ImageDraw, ImageTk
    import keyboard        # global hotkey to start/stop Enter+click spam — works even while the game has focus
    import pydirectinput   # DirectInput-style key injection — see the spam-loop comment below
except ImportError as e:
    tk.Tk().withdraw()
    messagebox.showerror("Maple Tapper Looker", f"Missing dependency: {e}\n\nRun:\npip install -r requirements.txt")
    sys.exit(1)

pydirectinput.FAILSAFE = False   # don't abort if the mouse happens to be at a screen corner
pydirectinput.PAUSE    = 0       # no built-in delay after every press()/click() call —
                                  # our own enter_interval/click_interval control the cadence instead

# The `tesseract` binary (not just the pytesseract wrapper) is required — if it's
# not yet on PATH (e.g. right after installing it, before a new shell picks up
# the PATH change), fall back to the standard Windows install location.
if platform.system() == "Windows":
    import shutil
    if not shutil.which("tesseract"):
        _default_tesseract = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
        if _default_tesseract.exists():
            pytesseract.pytesseract.tesseract_cmd = str(_default_tesseract)

# ── Elevation (Windows) ──────────────────────────────────────────────────────────
# keyboard.add_hotkey() installs a real global low-level hook — it does NOT need
# this window focused. The one thing that DOES break that: if the game itself
# runs elevated (as Administrator — common with anti-cheat) and this script does
# not, Windows' UIPI blocks a lower-privilege hook from seeing keystrokes while
# the elevated window has focus. Running this script elevated too fixes it.

def _is_admin() -> bool:
    if platform.system() != "Windows":
        return True
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _relaunch_as_admin():
    """Re-launch this same script/exe elevated (triggers a UAC prompt) and exit."""
    import ctypes
    skip = {"--elevate", "--no-elevate"}
    params = " ".join(
        f'"{a}"' if " " in a else a for a in sys.argv[1:] if a not in skip
    )
    if getattr(sys, "frozen", False):
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
    else:
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, f'"{__file__}" {params}', None, 1)
    sys.exit(0)

# ── Config ───────────────────────────────────────────────────────────────────

# When frozen by PyInstaller, __file__ resolves inside the bundle's internal/
# temp extraction path (not next to the .exe), so last_region.json would never
# be found (or persisted) between runs — always forcing the region selector
# open. Anchor to the .exe's own directory in that case instead.
if getattr(sys, "frozen", False):
    _BASE_DIR = Path(sys.executable).parent
else:
    _BASE_DIR = Path(__file__).parent
APP_WIDTH = 720          # window width: wide enough for three Potential cards side by side
UI_BG = "#09070D"
UI_SURFACE = "#17111F"
UI_BORDER = "#654575"
UI_BUTTON = "#654384"
UI_TEXT = "#FAF4FF"
UI_MUTED = "#CBBBD8"
UI_PRIMARY = "#F078CF"
UI_PRIMARY_ACTIVE = "#FFA6E8"
UI_ACCENT = "#A997FF"

REGION_FILE     = _BASE_DIR / "last_region.json"
MIN_READ_GAP      = 0.0    # optional extra delay between OCR reads (0 = back-to-back, as fast as possible)
RENDER_INTERVAL   = 0.05   # seconds between UI repaints — independent of the OCR read cadence
OCR_TARGET_HEIGHT = 100    # preprocess_for_ocr upscales toward this fixed output height instead of a fixed
                           # multiplier — on a higher-resolution screen the same UI renders at more raw pixels,
                           # so a fixed multiplier (the old OCR_SCALE) blew the image up further and slowed
                           # every read down, widening the window where a spammed click could still land
                           # between the "+" appearing and this loop noticing it. Capping the target keeps
                           # per-read latency roughly constant across screen sizes/regions. Never downscales
                           # (min scale 1.0) or upscales past 4x (min-caps overhead on an already-huge region).
OCR_SCALE_MIN     = 1.0
OCR_SCALE_MAX     = 4.0
# The delta popup renders its digits in a light, low-saturation blue-gray over a darker, far more
# saturated teal/olive panel — measured (168,190,198) directly off two different real screenshots of
# it. Converting straight to grayscale collapses much of that contrast away (digit and background can
# land at similar brightness once hue/saturation are discarded), which was leaving OCR reading
# digits close to 0% confidence and misreading them outright on some real captures. Masking on
# saturation/value in preprocess_for_ocr instead — bright AND desaturated pixels are digit ink,
# everything else is background — measured 90%+ confidence with exact correct reads on the same
# screenshots that plain grayscale failed on.
OCR_MASK_VALUE_MIN      = 140   # HSV V — digit pixels are brighter than the panel background
OCR_MASK_SATURATION_MAX = 70    # HSV S — digit pixels are far less saturated than the teal/olive panel
BEEP_COOLDOWN     = 1.5    # min seconds between beeps
CONFIRM_ATTEMPTS  = 5      # follow-up OCR reads tried after a raw detection before giving up on it as
                           # a false positive — spam is already stopped by then, so retrying costs
                           # nothing but a little time (see _ocr_loop for why this isn't just 1 try)

# Debug capture: whenever OCR sees text that looks like it might be a garbled number (digits present)
# but it doesn't parse as a valid "+<number>", save the raw crop here so real missed-detection cases
# can be collected from actual play and used to recalibrate OCR_MASK_*/etc. against real failures
# instead of guessing — this is the same "measure against a real screenshot" approach that fixed
# everything else OCR/auto-locate related so far this project. Rate-limited so a sustained streak of
# garbled reads doesn't flood the folder; saves both the raw crop and what the mask did to it, since
# both are useful for diagnosing which stage actually failed.
LOG_FILE               = _BASE_DIR / "log.txt"   # every line both tabs print, kept across restarts
DEBUG_CAPTURE_DIR      = _BASE_DIR / "debug_captures"
DEBUG_CAPTURE_COOLDOWN = 3.0

# Startup re-check of the captures the PREVIOUS run left behind: collecting images
# during play only pays off if something actually reads them back, and doing that by
# hand never happens. Every launch re-runs the current detection pipeline over the
# captures it hasn't judged yet and records the verdict in CAPTURE_CHECK_LEDGER, so
# each classifier change gets scored against real frames automatically — hit_*.png
# files carry the confirmed value in their name, which makes them a labelled
# correct/wrong test, and a miss_*_raw.png that now reads as a "+<number>" is a
# failure the current code has recovered.
#
# The ledger is also what "already checked" means: filenames are left untouched on
# purpose, because tools/build_digit_templates.py globs hit_*.png and parses the
# value straight out of the name — marking by renaming would quietly break template
# rebuilds. It doubles as crash protection, since a run that dies halfway keeps the
# verdicts it already wrote and resumes from there rather than starting over.
# hit captures whose filename-encoded value is known NOT to match the image, from
# before read_delta was fixed to return the exact frame that produced a result (it
# used to re-grab a separate, later screenshot that could show a different number).
# Their labels can't be trusted, so they are neither training data nor a fair test:
# grading against them would report two permanent regressions that no classifier
# change can ever fix. Lives here rather than in tools/build_digit_templates.py —
# which is where it started, and still consumes it — because the startup re-check
# needs it too and tools/ is not bundled into the exe.
KNOWN_BAD_CAPTURES = {
    "hit_20260914_231259_+633221.png",
    "hit_20260914_233154_+17971.png",
}

CAPTURE_CHECK_LEDGER  = DEBUG_CAPTURE_DIR / "_checked.json"
CAPTURE_CHECK_CUTOFF  = "20260914"   # ignore captures stamped before this date (YYYYMMDD)
CAPTURE_CHECK_YIELD   = 0.004        # pause between images so the OCR loop keeps priority
CAPTURE_CHECK_FLUSH   = 200          # write the ledger every N images, not just at the end
HIT_CAPTURE_RE  = re.compile(r"^hit_(\d{8})_\d{6}_([+-]?\d+)\.png$")
MISS_CAPTURE_RE = re.compile(r"^miss_(\d{8})_\d{6}_raw\.png$")

ENTER_HOTKEY    = "f9"    # toggles Enter+Left-Click spam on/off — starts OFF
ENTER_INTERVAL  = 0.16    # seconds between spammed Enter presses (160ms)
CLICK_INTERVAL  = 0.24    # seconds between spammed left-clicks (240ms)
SPAM_JITTER     = 0.3     # +/- fraction of randomness applied to each interval above,
                          # so presses/clicks don't land on a perfectly robotic fixed cadence
BEEP_HOTKEY     = "f10"   # mutes/unmutes the detection beep — starts UNMUTED

AUTOLOCATE_HOTKEY = "f7"   # scans the screen for the Combat Power Change panel and snaps the box + cursor to it
LABEL_TEMPLATE_PATH = Path(__file__).parent / "assets" / "reference" / "combat_power_label.png"
AUTOLOCATE_MIN_CONFIDENCE = 0.75    # cv2.TM_CCOEFF_NORMED score below this is treated as "not found"
AUTOLOCATE_COARSE_TRUST = 0.85      # coarse-to-fine result below this -> full-resolution sweep as well

# Cubes: the Potential panel. Anchored on its "Potential" label (assets/reference/
# potential_label.png, cut from potential_example.png) the same way Flames anchors on
# "Combat Power Change"; the three stat lines sit at a fixed offset below it. Ratios are
# measured against the label's own size so they hold at any UI scale: label at (11,294)
# 50x15, the 3-line block at (90,306) 210x70 in the reference screenshot.
POTENTIAL_LABEL_PATH = Path(__file__).parent / "assets" / "reference" / "potential_label.png"
# "Remaining" text above the cube-count pill in the Bright reset dialog. The pill sits at a
# different place on Reset x1 and Reset x3, but always straight under this label.
REMAINING_LABEL_PATH = Path(__file__).parent / "assets" / "reference" / "remaining_label.png"
REMAINING_COUNT_BOX = (0.0, 3.5, 1.0, 1.6)      # (dx, dy, w, h) in "Remaining" label units
POTENTIAL_BLOCK_DX_RATIO = 79 / 50
POTENTIAL_BLOCK_DY_RATIO = 12 / 15
POTENTIAL_BLOCK_W_RATIO  = 250 / 50   # 210 fit "Skill Cooldowns -2 sec" with room; longer names exist
POTENTIAL_BLOCK_H_RATIO  = 70 / 15
CUBES_REGION_FILE = _BASE_DIR / "last_cubes_region.json"
CUBES_PRESETS_FILE = _BASE_DIR / "cubes_presets.json"    # {name: goal dict}, one per item you cube
CUBES_TARGET_FILE = _BASE_DIR / "last_cubes_target.json"
# What the Cubes tab lets you pick, and the words the OCR'd stat line must contain for
# each (the game's own spelling, from real captures under assets/reference/). Unit is
# what the line's value carries: '%' for everything except cooldowns (seconds).
POTENTIAL_STATS = (
    ("STR",             ("str",),               "%"),
    ("DEX",             ("dex",),               "%"),
    ("INT",             ("int",),               "%"),
    ("LUK",             ("luk",),               "%"),
    ("All Stats",       ("all", "stats"),       "%"),
    ("Attack Power",    ("attack", "power"),    "%"),
    ("Magic Attack",    ("magic", "att"),       "%"),
    ("Boss Damage",     ("boss", "damage"),     "%"),
    ("Ignore Defense",  ("ignore", "defense"),  "%"),
    ("Critical Damage", ("critical", "damage"), "%"),
    ("Item Drop Rate",  ("drop", "rate"),       "%"),   # 'item' is OCR-flaky ('Iterm' seen); 'drop rate' is enough
    ("Mesos Obtained",  ("mesos", "obtained"),  "%"),
    ("Skill Cooldowns", ("skill", "cooldowns"), "sec"),
)
# Attack Power / Magic ATT also come as FLAT lines ('Attack Power +32'); those are not the
# ones anyone cubes for and are ignored automatically because every option above is
# defined by unit - a flat value never counts toward a % goal, in total or combo mode.
# The tier squares beside each line are shown for information only; the target is
# purely the numbered total for the picked stat, whatever tier the lines are.
# After a cube, the loop does not read on a timer - it polls the box until the pixels
# differ from the pre-roll frame (the panel has redrawn with NEW lines), then OCRs once.
# A timer would read stale lines on a slow client and could stop on the previous roll.
CUBES_CHANGE_POLL   = 0.03   # seconds between cheap pixel-difference checks while waiting for the redraw
CUBES_CHANGE_FRAC   = 0.004  # fraction of pixels that must differ to count as "the panel changed"
CUBES_CHANGE_TIMEOUT = 1.0   # longest wait for the panel to change before assuming the press was dropped.
                             # Deliberately generous: waiting half a second too long costs half a second,
                             # while pressing again too early spends a cube and can roll away a result
                             # nobody ever saw
CUBES_CHANGE_MIN_WAIT = 0.35  # ...and the shortest. The wait between the two is learned from the redraws
CUBES_CHANGE_SAFETY = 3.0    # this run has actually taken: 3x the slowest, so a merely slow roll is never
                             # re-pressed (a needless re-press spends a cube and can roll a match away)
CUBES_SETTLE_MAX     = 1.5   # after the first changed frame, wait up to this long for the panel to be back (the blink)
CUBES_MULTI_CARD_DELAY = 0.1  # let a multi-card (Reset x3) panel draw before looking at it
CUBES_ICONS_MAX_WAIT = 0.6    # ...then wait up to this long for every card's tier icons to appear.
                              # They are drawn before the stat text, so icons present = text coming
CUBES_HIT_CONFIRMS = 2        # a match must still be there on a fresh read before the run stops;
                              # one bad read must never end a run or roll a real hit away
CUBES_STALE_WINDOW = 0.30    # after the panel blanks the game repaints the PREVIOUS roll's lines for up
                             # to 0.23 s. They are crisp and they read perfectly - as the wrong roll - so
                             # the only defence is to not look during that window (measured at 30 fps)
CUBES_TEXT_SETTLE_CAP = 0.35  # once the text is up, wait at most this long for it to hold perfectly
                             # still. Something in the panel always animates a little, and a run must
                             # not pay the full settle timeout on every roll because of it
CUBES_INK_SETTLED    = 0.0005 # two frames whose text masks differ by less than this are the same text.
CUBES_SAME_ROLL_INK  = 0.01   # ...and this much looser cut answers a different question: not "has it
                              # finished drawing" but "is this the same roll I already counted". A
                              # refused press brings the previous panel back whole, so the masks differ
                              # only by shimmer; a real roll rewrites whole lines. The roll log carries
                              # the measured figure ("ink 0.004") so the gap between the two can be seen.
                              # Measured on synthetic panels: a repeat differs by at most 0.0008, a new
                              # roll by at least 0.0496. Err tight - missing a repeat only leaves the old
                              # double count, while dropping a real roll would stop it being read at all.
                              # Tight on purpose: a panel 95% drawn still reads wrong (it drops a line),
                              # and its mask is ten times further off than this
CUBES_STILL_MAX      = 0.25  # once the text is back, wait at most this long for it to hold still - the Glowing
                             # window never goes fully still (the cube's glow animates), so a long wait is a long stall
CUBES_BLANK_INK      = 0.0002 # below this the panel is really gone. The mask collapses fast as the
                              # panel dims (70% brightness is already 0.001), so only a near-black
                              # frame counts - a dim one must not read as "the panel vanished"
CUBES_BLANK_POLLS    = 2      # ...and it has to stay gone this many polls running. One dim frame was
                              # being read as a whole roll, which then came back showing the same lines
CUBES_MIN_TEXT_INK   = 0.008 # fraction of OCR-mask ink that means "the stat lines are on screen" (real panels 0.02-0.05)
# One cube is exactly one fixed input sequence - left click, Enter, Enter - with a short gap
# between presses so the game registers each. No continuous spam: a fixed sequence can't
# land a press mid-read, so there is nothing to freeze and no race with the change detector.
# The pause before the first press is learned, not fixed. A fixed one cannot win:
# it is paid on every roll, including the ones that would have landed anyway, so
# at 0.30s against a 0.90s refusal it has to convert more than one roll in three
# just to break even - and measured, it converted about that many. Worse, the
# landing rate swings between sessions with nothing changed (22% and 1% on the
# same build), so there is no constant to hard-code. This starts at nothing and
# finds the smallest delay that lands, this session, on this machine.
CUBES_PRESS_DELAY_UP   = 0.05  # a refused press: wait this much longer next time
CUBES_PRESS_DELAY_DOWN = 0.01  # ...and creep back down, so it never settles high for nothing - but only
CUBES_PRESS_DELAY_STREAK = 10  # after this many clean presses in a row. Shaving after every one keeps
                               # walking back under what the game needs: simulated, that caps landing at
                               # 80%, while waiting for a streak holds 93-97% and is faster at every
                               # threshold tried (0.57-0.95s a roll, against 0.73s for a fixed 0.30s wait)
CUBES_PRESS_DELAY_MAX  = 0.60  # ...and never wait longer than this, whatever happens
CUBES_PRESS_GAP = 0.05       # seconds between the presses of one sequence (jittered +/-30%)
CUBES_SEQUENCE_ENTERS = 3    # Enters after the click - the default; each cube type sets its own. A
                             # dropped press is
                             # covered by the re-send below, not by extra presses (each is 50 ms per roll)
CUBES_SEQUENCE_RETRIES = 2   # re-send the sequence this many times if the panel doesn't change
CUBES_STUCK_SECONDS = 20     # ...but a refused press is NOT "no change": the panel comes back whole and
                             # something always shimmers, so the retry count above restarts and the run
                             # presses forever. Seen on a friend's Reset x3 with fewer than 3 cubes left:
                             # it clicked until he stopped it by hand. So bound it in time instead - no
                             # counted roll for this long and the run is over. The longest real gap
                             # between two counted rolls across every logged session (9,500 rolls, both
                             # machines, Bright/Glowing, x1/x3) is 4 s, so this sits 5x clear of it.
CUBES_SNAP_COOLDOWN = 0.3    # seconds between saved panel pictures of the SAME kind; hits and vanished
                             # matches are never skipped - they are the ones worth having
CUBES_SNAP_CONTEXT_PAD = 260 # pixels of screen kept around the box in the "_game" picture, so a bad
                             # read can be checked against what the game was actually showing
CUBES_SNAP_CONTEXT_SCALE = 2 # ...saved at 1/this size (about 120 KB instead of 330 KB)
CUBES_SNAP_KEEP = 120        # how many to keep OF EACH KIND, so a run of doubtful reads can never push
                             # the hits out; ~6 KB each, so a full set is a couple of MB
LINE_TEMPLATES_ASSET = Path(__file__).parent / "assets" / "line_templates.json"
LINE_TEMPLATES_FILE = _BASE_DIR / "cubes_line_templates.json"   # what this machine has learned since
CUBES_TEMPLATE_SAVE_EVERY = 10  # new line pictures learned before writing them out
CUBES_LINE_CACHE_MAX = 4000  # stat lines remembered by their pixels; cleared wholesale when full
                             # (14 stats x a handful of values x 3 positions is far below this)
CUBES_COUNT_EVERY = 10       # re-read the Remaining count every N rolls; in between it is tracked
                             # locally (one press spends one cube per AFTER card)
# Flames uses the same sequence; its dialog can need another press (confirm popups), so
# a no-change wait is short and simply leads to the next sequence rather than a stop.
FLAMES_CHANGE_TIMEOUT = 1.0  # seconds to wait for the box to redraw after a sequence
FLAMES_READ_WAIT = 1.0       # seconds to wait for one OCR read of the settled frame
# The material row under the panel: the cube type in use sits on a cyan-highlighted slot
# (rgb ~(80,197,220)), 38x38 px, always 192 px below the "Potential" label, sliding
# sideways to whichever slot is selected. When that cube type runs out the game
# deselects it - no cyan slot anywhere, pill reads "Select a material item to use." -
# and that is the signal to stop instead of spamming through the game's prompts.
# Measured on four reference screenshots; ratios are against the label size.
CUBES_ROW_DY_RATIO  = 192 / 15      # label top -> highlight top
CUBES_ROW_H_RATIO   = 38 / 15       # highlight height (the row of slots)
CUBES_ROW_X0_RATIO  = -4 / 50       # search strip starts just left of the label's x
CUBES_ROW_W_RATIO   = 400 / 50      # ...and spans the whole slot row
CUBES_HIGHLIGHT_MIN_PX = 300        # cyan pixels needed to count as a highlighted slot (a full one is ~1400)
CUBES_EMPTY_CONFIRM = 0.18          # ...and the highlight pulses, so "empty" is only believed if it is
                                    # still empty this long later - caught at ~660px mid-pulse in play
POTENTIAL_TARGET_HEIGHT = 210    # ~30px per stat line after upscaling (3 lines in the block)
# EACH stat line has its own small lettered square (R/E/U/L) at its left, coloured by that
# line's tier - an item can be L / U / U. Measured: 10x9 px at x 99..108, y 310..318 for
# the first line, i.e. block-relative x 9..19, y 4..13, lines 25 px apart. Colours, all
# measured on real captures under assets/reference/ (hue on PIL's 0-255 scale):
#   rare      (102,255,255) cyan    hue 127
#   epic      (187,119,255) purple  hue 191
#   unique    (255,204,  0) yellow  hue  34
#   legendary (204,255,  0) lime    hue  51
# Unique and legendary are only 17 hue units apart, so those two ranges are tight; the
# other gaps are wide.
POTENTIAL_ICON_X_FRAC = (9 / 210, 19 / 210)     # of block width
POTENTIAL_ICON_Y_FRAC = (4 / 70, 13 / 70)       # of block height, first line
POTENTIAL_LINE_STEP_FRAC = 25 / 70


class CubeProfile:
    """Everything the Cubes tab needs to know about ONE cube type's Potential
    panel: the label image to anchor on, where the three stat lines and
    their tier icons sit relative to it, and where the material row is.
    Glowing/Mystical/Hard/Solid cubes all share one panel layout (verified
    on 12 captures); Bright cubes get their own profile so their panel can
    be calibrated independently once a capture exists."""
    def __init__(self, name, label_path, block=(79 / 50, 12 / 15, 250 / 50, 70 / 15),
                 icon_x=(9 / 210, 19 / 210), icon_y=(4 / 70, 13 / 70), line_step=25 / 70,
                 row=(-4 / 50, 192 / 15, 400 / 50, 38 / 15), target_height=210, calibrated=True,
                 pick_label="only", cubes_left="highlight", count_box=None, commit_on_match=True,
                 enters=CUBES_SEQUENCE_ENTERS, stale_window=0.0, learn_press_delay=False):
        self.name = name
        self.label_path = label_path
        self.pick_label = pick_label          # "only": one label expected; "rightmost": AFTER card of a BEFORE/AFTER pair
        self.cubes_left = cubes_left          # "highlight": cyan slot in the material row; "count": OCR a remaining-count pill
        self.count_box = count_box            # unused since the pill is anchored to the "Remaining" label (see REMAINING_COUNT_BOX)
        self.commit_on_match = commit_on_match  # False: the game shows the result before you commit, so a match means STOP, don't press
        self.enters = max(1, int(enters))     # Enters after the click; Glowing rolls on the first one
        self.learn_press_delay = learn_press_delay   # find the pause before the first press by trying:
                                              # the game refuses a press that comes too soon after the
                                              # last roll, and how soon is too soon varies by session
        self.stale_window = stale_window      # Bright repaints the PREVIOUS roll's lines for a moment
                                              # after the blank; Glowing does not, so it waits for nothing
        self.block_dx, self.block_dy, self.block_w, self.block_h = block
        self.icon_x, self.icon_y, self.line_step = icon_x, icon_y, line_step
        self.row_x0, self.row_dy, self.row_w, self.row_h = row
        self.target_height = target_height
        self.calibrated = calibrated
        self._label_gray = None

    def label_gray(self):
        if self._label_gray is None:
            self._label_gray = np.array(Image.open(self.label_path).convert("L"))
        return self._label_gray

    def block_for(self, label_xy, label_wh):
        x, y = label_xy
        sh, sw = label_wh
        return (round(x + self.block_dx * sw), round(y + self.block_dy * sh),
                round(self.block_w * sw), round(self.block_h * sh))

    def row_for(self, label_box):
        lx, ly, sw, sh = label_box
        return (round(lx + self.row_x0 * sw), round(ly + self.row_dy * sh),
                round(self.row_w * sw), round(self.row_h * sh))


CUBE_PROFILES = {
    # Glowing rolls on one click + one Enter; the second is a spare in case one
    # gets dropped. Bright needs two, so it sends three.
    "glowing": CubeProfile("Glowing", POTENTIAL_LABEL_PATH, enters=2, learn_press_delay=True),
    # Bright cubes use the game's Reset dialog: BEFORE and AFTER cards side by side, the new
    # roll shown BEFORE you commit, "Reset x1" to roll again (which makes AFTER the new
    # BEFORE). Measured on assets/reference/bright_example.png: Flames' own "Combat Power
    # Change" template finds both cards at 1.000; the rightmost is AFTER, and its three lines
    # sit ~100 px ABOVE that label (block 202x70 at (288,312) for a 146x10 label at
    # (324,413)), icons at the same per-line positions and tier colours as the Potential
    # panel. Cubes left is the "Remaining" pill bottom-left, 258 px left / 213 px below the
    # label. A match means stop and leave the dialog for the user - pressing would reset it.
    "bright": CubeProfile("Bright", LABEL_TEMPLATE_PATH,
                          block=(-36 / 146, -101 / 10, 202 / 146, 70 / 10),
                          icon_x=(9 / 202, 19 / 202), icon_y=(6 / 70, 16 / 70), line_step=24 / 70,
                          pick_label="rightmost", cubes_left="count",
                          count_box=(-258 / 146, 213 / 10, 58 / 146, 20 / 10),
                          # No learned pause: tried in v1.37.0 and it only cost time. It climbed
                          # to the 0.60s cap and the refusals stayed at 0.84 a roll, taking the
                          # cube from 1.56s to 2.11s. Bright's repeat is not a press sent too
                          # early - waiting longer does not stop it. Glowing's is, and keeps it.
                          commit_on_match=False, enters=3, stale_window=CUBES_STALE_WINDOW),
}
CUBE_TYPE_DEFAULT = "glowing"
# Which item the cubes are going into. Nothing in a run reads this - it only
# goes in the log, so the rolls can be split by slot later: every slot has its
# own potential pool, and mixing two slots' rolls into one table makes both
# wrong. "not set" keeps it optional - an unlabelled session is still a valid
# session, just not one the per-slot statistics can use.
CUBE_ITEM_NONE = "not set"
CUBE_ITEMS = (CUBE_ITEM_NONE, "accessories", "belt", "weapon", "secondary", "emblem",
              "heart", "boots", "gloves", "cape", "hat", "top", "bottom", "shoulder", "badge")
# The Cubes tab is tinted with the chosen cube's colour: the Glowing cube's cyan
# glow (#50C4D9 in the game) and the Bright cube's magenta (#A032A8), both
# darkened so the cards and text stay readable.
CUBE_TINTS = {"glowing": "#0E3F4F", "bright": "#3F0F47"}


def active_cube_profile():
    """The profile for the cube type chosen in the Cubes tab (persisted in
    MODE_FILE); Glowing until told otherwise."""
    try:
        key = json.loads(MODE_FILE.read_text(encoding="utf-8")).get("cube_type")
    except Exception:
        key = None
    return CUBE_PROFILES.get(key, CUBE_PROFILES[CUBE_TYPE_DEFAULT])
POTENTIAL_TIER_HUES = (("unique", 20, 42), ("legendary", 43, 75), ("rare", 100, 160), ("epic", 170, 220))
POTENTIAL_TIERS = ("rare", "epic", "unique", "legendary")   # ascending
POTENTIAL_TIER_COLOURS = {"rare": "#66FFFF", "epic": "#BB77FF", "unique": "#FFCC00", "legendary": "#CCFF00"}
# Words as well as digits here, so Tesseract keeps its full alphabet; the stat line text is
# bright and desaturated on a dark card, so the Flames colour mask isolates it unchanged.
POTENTIAL_OCR_CONFIG = r'--psm 6 -c tessedit_char_whitelist=+-0123456789%ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz: '
POTENTIAL_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z ]*?):?\s*([+-]\d+(?:%|[A-Za-z]+)?)\d?$")  # trailing \d?: 'INT:+10%6' seen once
POTENTIAL_VALUE_RE = re.compile(r"([+-])(\d+) ?(%|[A-Za-z]+)?")  # sign, number, unit ('' / '%' / 'sec')
AUTOLOCATE_SCALES = np.linspace(0.5, 2.0, 31)   # search these template scales to handle different UI/DPI scaling
# Both the BEFORE and AFTER panels show a "Combat Power Change" label (BEFORE's value is always 0), so
# template matching finds two near-identical matches — the rightmost one is always the AFTER panel, which
# is the one that actually carries a value. These ratios (label size -> number field offset/size) were
# measured directly off assets/reference/combat_power_label.png vs the number field beneath it in the
# screenshot it was cropped from, expressed relative to the matched label's own size so they still hold
# at whatever scale the label was actually found at.
LABEL_TO_NUMBER_DX_RATIO = -11 / 146
LABEL_TO_NUMBER_DY_RATIO = 27 / 10
NUMBER_WIDTH_RATIO       = 154 / 146
NUMBER_HEIGHT_RATIO      = 22 / 10
# The number field's exact measured height above is a snug fit around the digits, which was clipping
# their tops/bottoms just enough to hurt OCR — pad it out top and bottom by this fraction of the label's
# own height on each side.
NUMBER_VERTICAL_PAD_RATIO = 0.6


def cp_number_box(ax, ay, sw, sh):
    """The Combat Power number field under a "Combat Power Change" label found
    at (ax, ay) with size (sw, sh) - padded top and bottom (see above)."""
    pad = round(sh * NUMBER_VERTICAL_PAD_RATIO)
    return (round(ax + LABEL_TO_NUMBER_DX_RATIO * sw), round(ay + LABEL_TO_NUMBER_DY_RATIO * sh) - pad,
            round(sw * NUMBER_WIDTH_RATIO), round(sh * NUMBER_HEIGHT_RATIO) + pad * 2)

# Same idea for the Reset button(s) beneath the panels — measured the same way (BEFORE label
# top-left to button top-left), so the cursor can be moved onto the actual button (center of this
# rect) instead of onto the number field. The button row is centered under the WHOLE dialog rather
# than fixed relative to the BEFORE panel, so its offset from BEFORE's label genuinely differs
# between a Reset x1 dialog (2 panels wide, measured from assets/reference/combat_power_label.png's
# own screenshot) and a Reset x3 dialog (4 panels wide, measured from a Reset x3 screenshot) — one
# set of ratios does not work for both, so _auto_locate() picks between them by detected layout.
LABEL_TO_RESET_X1_DX_RATIO = 68 / 146
LABEL_TO_RESET_X1_DY_RATIO = 131 / 10
RESET_X1_WIDTH_RATIO       = 247 / 146
RESET_X1_HEIGHT_RATIO      = 29 / 10

LABEL_TO_RESET_X3_DX_RATIO = 825 / 277
LABEL_TO_RESET_X3_DY_RATIO = 246 / 19
RESET_X3_WIDTH_RATIO       = 344 / 277
RESET_X3_HEIGHT_RATIO      = 55 / 19

AUTOLOCATE_MOVE_DURATION = 0.55   # seconds to glide the cursor to the Reset button, instead of teleporting
AUTOLOCATE_MOVE_STEPS    = 45     # interpolation steps across that duration — pydirectinput's own
                                  # duration/tween params are accepted but silently ignored (always an
                                  # instant jump), so the easing is done by hand here
AUTOLOCATE_MOVE_JITTER_PX = 4     # max sideways wobble off the straight-line path, shrinking to 0 as it
                                  # nears the target — reads as a human hand instead of a robotic slide

# psm 6 = "uniform block of text" — the box may contain the label line above
# the number, so don't assume a single line. Whitelist keeps OCR focused on
# the characters a delta number can actually contain. Plain grayscale+upscale
# (no binarization) turned out to OCR this font far more reliably than any
# brightness threshold — thresholding was breaking up the dashed/outlined
# strokes of the game's stylized digits.
OCR_CONFIG = r'--psm 6 -c tessedit_char_whitelist=+-0123456789,'

PLUS_NUMBER_RE = re.compile(r'\+\d[\d,]*\d')  # "+<number>" only, by design: a negative/bad reset
                                               # result should NOT count as detected, so the spam
                                               # keeps re-rolling through it — only a positive result
                                               # stops it. (A wide auto-locate box spanning multiple
                                               # AFTER panels still works fine with this: .search()
                                               # finds the first "+" among them, if any appear.)
                                               # Must END on a digit: Tesseract sometimes tacks a
                                               # stray comma onto the end ('+19,525,' seen on a real
                                               # capture) and the old '\+[\d,]{2,}' swallowed it
                                               # into the displayed/logged value.

# Template matching for the digits/sign, tried before ever falling back to Tesseract. Tesseract has
# a documented failure mode on this exact font (dropping the leading '+' — see _trim_to_text_band —
# and misreading digits under real gameplay conditions), while matching each character against known
# reference glyphs captured from actual CONFIRMED-correct detections scored 100% accuracy across every
# usable real example collected so far (54/54 images, 370/370 characters, leave-one-out cross-
# validated). It's also faster per read (~62ms vs Tesseract's ~135ms on the same crop). Templates are
# built offline from debug_captures/hit_*.png (see assets/digit_templates.npz) — this is deliberately
# not an online/self-updating system: new captures don't change live behavior until someone rebuilds
# and redeploys the template file, so a bad capture can't silently degrade detection on its own.
DIGIT_TEMPLATE_PATH   = Path(__file__).parent / "assets" / "digit_templates.npz"


_cv2 = None


def _load_cv2():
    """cv2 is imported here, on demand, instead of at the top with everything
    else - it is only used by F7 auto-locate (matchTemplate over the whole
    desktop at 31 scales, which numpy can't do fast enough: an FFT version
    measured 10x slower). Measured inside the frozen exe, `import cv2` alone
    cost 1.27 s of a 2.65 s launch: Windows has to map and security-check the
    86 MB cv2.pyd that was just written to %TEMP%. Deferring it moves that
    cost from every launch to the first F7 press, where it isn't noticed.
    Called once at startup on a background thread so even that is warm by
    the time anyone presses F7."""
    global _cv2
    if _cv2 is None:
        import cv2
        _cv2 = cv2
    return _cv2


def locate_label(full_gray, tmpl_gray, max_peaks=4):
    """Multi-scale TM_CCOEFF_NORMED search for *tmpl_gray* in *full_gray*.
    Returns (best_score, peaks, (h, w)) where peaks are the (x, y) top-left
    corners of every distinct match at the best scale, strongest first, and
    (h, w) is the template size at that scale. Shared by Flames (Combat
    Power Change label) and Cubes (Potential label)."""
    cv2 = _load_cv2()
    th, tw = tmpl_gray.shape

    def match(img, scale):
        rt = cv2.resize(tmpl_gray, (max(1, round(tw * scale)), max(1, round(th * scale))))
        if rt.shape[0] > img.shape[0] or rt.shape[1] > img.shape[1]:
            return -1.0, None, rt.shape
        res = cv2.matchTemplate(img, rt, cv2.TM_CCOEFF_NORMED)
        return cv2.minMaxLoc(res)[1], res, rt.shape

    # Coarse-to-fine: pick the scale on a half-size desktop (4x cheaper per pass,
    # 31 passes), then match at full size only at that scale and its neighbours.
    # A full-size sweep of a 4480x1440 desktop took ~4 s; this is under 1 s.
    half = cv2.resize(full_gray, (full_gray.shape[1] // 2, full_gray.shape[0] // 2))
    coarse = [(match(half, sc / 2)[0], i) for i, sc in enumerate(AUTOLOCATE_SCALES)]
    best_i = max(coarse)[1]
    best_val, best_res, best_shape = -1.0, None, None
    for i in range(max(0, best_i - 1), min(len(AUTOLOCATE_SCALES), best_i + 2)):
        maxval, res, shape = match(full_gray, AUTOLOCATE_SCALES[i])
        if maxval > best_val:
            best_val, best_res, best_shape = maxval, res, shape
    if best_val < AUTOLOCATE_COARSE_TRUST:
        # A 10 px label is 5 px at half size - too small to pick the scale from
        # (seen: the coarse pass chose 0.6x while the full-size match at 1.0x was
        # perfect). When the coarse pick is doubtful, do the full sweep.
        for scale in sorted(AUTOLOCATE_SCALES, key=lambda sc: abs(sc - 1.0)):   # 1.0x first: the usual case
            maxval, res, shape = match(full_gray, scale)
            if maxval > best_val:
                best_val, best_res, best_shape = maxval, res, shape
            if best_val >= 0.95:
                break
    if best_res is None or best_val < AUTOLOCATE_MIN_CONFIDENCE:
        return best_val, [], best_shape
    sh, sw = best_shape
    work = best_res.copy()
    peaks = []
    for _ in range(max_peaks):
        _, maxval, _, maxloc = cv2.minMaxLoc(work)
        if maxval < AUTOLOCATE_MIN_CONFIDENCE:
            break
        peaks.append(maxloc)
        x, y = maxloc
        work[max(0, y - sh // 2):min(work.shape[0], y + sh // 2),
             max(0, x - sw // 2):min(work.shape[1], x + sw // 2)] = -1.0
    return best_val, peaks, best_shape


def _stretched_value(hsv):
    """The V channel of an HSV crop, stretched to the full 0-255 range.

    Both the OCR mask and the template key binarise on this rather than on the
    raw brightness: the game draws a freshly rolled card dimmer for about half
    a second, and a monitor darker than the one a template was built on shifts
    every stroke the same way. A fixed cut against raw V erodes the thin
    antialiased edges, so the same line binarises differently and hashes to a
    different key - the table fills with duplicates that never match again."""
    value = hsv[..., 2]
    lo, hi = int(value.min()), int(value.max())
    if hi - lo > 20:                       # a flat crop would only amplify noise
        return (value - lo) * 255 // (hi - lo)
    return value


def _ocr_mask(img):
    """The text of a crop, as black on white, ready for the OCR.

    The brightness is stretched first: a card the game has just rolled is drawn
    dimmer for around half a second, and a fixed cut discards that text
    entirely. Stretching makes the cut relative to the crop, so a dim card and
    a bright one both read - measured on a recording, it takes the time to a
    correct read from 0.86 s down to 0.36 s."""
    hsv = np.array(img.convert("HSV")).astype(int)
    ink = ((_stretched_value(hsv) > OCR_MASK_VALUE_MIN)
           & (hsv[..., 1] < OCR_MASK_SATURATION_MAX))
    return Image.fromarray(np.where(ink, 0, 255).astype("uint8"), mode="L"), ink


def read_potential_tiers(img, profile=None):
    """Tier of each of the three stat lines, from the colour of the lettered
    icon beside it: a list of 3 entries, each 'rare' / 'epic' / 'unique' /
    'legendary' or None (no saturated icon there - line absent, panel not
    showing, box misplaced). The item's own rank is the first line's tier."""
    profile = profile or active_cube_profile()
    w, h = img.size
    hsv_all = np.array(img.convert("HSV")).astype(int)
    x0, x1 = (round(w * f) for f in profile.icon_x)
    tiers = []
    for i in range(3):
        y0 = round(h * (profile.icon_y[0] + i * profile.line_step))
        y1 = round(h * (profile.icon_y[1] + i * profile.line_step))
        hsv = hsv_all[y0:max(y0 + 1, y1), x0:max(x0 + 1, x1)]
        coloured = (hsv[..., 1] > 100) & (hsv[..., 2] > 120)
        tier = None
        if coloured.sum() >= 6:
            hue = int(np.median(hsv[..., 0][coloured]))
            tier = next((name for name, lo, hi in POTENTIAL_TIER_HUES if lo <= hue <= hi), None)
        tiers.append(tier)
    return tiers


# What each line can actually roll at unique and legendary, from
# tools/potential_lines.txt. A value that is not in here did not come from the
# game: the panel was caught mid-draw, or a glyph broke. Rare and epic are left
# out on purpose - nobody cubes for them, so their values are not checked.
POTENTIAL_LINE_VALUES = {
    ("All Stats", "legendary", "%"): (9, 10),
    ("All Stats", "unique", "%"): (6, 7),
    ("Attack Power", "legendary", "%"): (12, 13),
    ("Attack Power", "unique", "%"): (9, 10),
    ("Boss Damage", "legendary", "%"): (35, 40, 45),
    ("Boss Damage", "unique", "%"): (30, 35),
    ("Critical Damage", "legendary", "%"): (8,),
    ("Critical Rate", "legendary", "%"): (12, 13),
    ("Critical Rate", "unique", "%"): (9, 10),
    ("DEX", "legendary", "%"): (12, 13),
    ("DEX", "unique", "%"): (9, 10),
    ("Damage", "legendary", "%"): (12, 13),
    ("Damage", "unique", "%"): (9, 10),
    ("INT", "legendary", "%"): (12, 13),
    ("INT", "unique", "%"): (9, 10),
    ("Ignore Defense", "legendary", "%"): (35, 40, 45),
    ("Ignore Defense", "unique", "%"): (30, 35),
    ("Item Drop Rate", "legendary", "%"): (20,),
    ("LUK", "legendary", "%"): (12, 13),
    ("LUK", "unique", "%"): (9, 10),
    ("Magic Attack", "legendary", "%"): (12, 13),
    ("Magic Attack", "unique", "%"): (9, 10),
    ("Max HP", "legendary", "%"): (12, 13),
    ("Max HP", "unique", "%"): (9, 10),
    ("Max MP", "legendary", "%"): (12, 13),
    ("Max MP", "unique", "%"): (9, 10),
    ("Mesos Obtained", "legendary", "%"): (20,),
    ("STR", "legendary", "%"): (12, 13),
    ("STR", "unique", "%"): (9, 10),
    ("Skill Cooldowns", "legendary", "sec"): (-2, -1),
    ("Skill MP Cost", "legendary", "%"): (-35, -30, -17, -15),
}


def _value_fits_tier(stat, tier, value):
    """Could this line really show this value at this tier? True when it could,
    or when there is nothing in the table to judge it by."""
    if tier not in ("unique", "legendary") or not value:
        return True
    m = re.fullmatch(r"([+-]?\d+)\s*(%|sec)?", value.strip())
    if not m:
        return True                      # a sentence line - nothing to checkxx
    shape = m.group(2) or "n"
    allowed = POTENTIAL_LINE_VALUES.get((stat, tier, shape))
    # By size: the table may say -2 and the line may read 2, or the other way.
    return allowed is None or abs(int(m.group(1))) in {abs(v) for v in allowed}


POTENTIAL_MAX_PERCENT = 60   # the biggest percentage a single potential line can give is 40% (Boss
                             # Damage / Ignore Defense); anything past this is a broken read, not a roll


def _drop_impossible(lines, tiers):
    """Blank the value of any line the tier says could not read that way. The
    text is kept so the log shows what was seen; without a value the line counts
    for nothing and the roll is treated as doubtful, which forces a re-read."""
    out = []
    for i, (stat, value) in enumerate(lines):
        tier = tiers[i] if i < len(tiers) else None
        broken = _name_is_suspect(stat) or not _value_fits_tier(stat, tier, value)
        # "??" marks a line the gates threw out, so the log says which one and
        # nothing downstream mistakes it for a line that simply has no number
        # (a sentence line like "HP Recovery Items and Skills.." has none).
        out.append((f"?? {stat} {value}", None) if value and broken else (stat, value))
    return out


def _percent_is_impossible(value):
    """Is this a percentage no single line could ever show?"""
    m = re.fullmatch(r"[+-]?(\d+)\s*%", (value or "").strip())
    return bool(m) and int(m.group(1)) > POTENTIAL_MAX_PERCENT


# Every line name the app can recognise - the ones it can aim for, plus the
# ones it only has to read without mistaking them for garbled text.
KNOWN_LINE_NAMES = tuple(n for n, _w, _u in POTENTIAL_STATS) + (
    "Critical Rate", "Damage", "Max HP", "Max MP", "Skill MP Cost", "DEF",
    # Sentence lines - no number to read, but real lines all the same. Tesseract
    # drops the spaces, so the squashed form is listed as well.
    "HP Recovery Items and Skills", "HPRecoveryItemsandSkills")
NAME_SNAP_CUTOFF = 0.85   # this close to a real name: correct it ("Baoss Damage" -> "Boss Damage")
NAME_SUSPECT_CUTOFF = 0.5 # merely this close: a mangled name, not a line we don't know - refuse it.
                          # Real lines the table does not list score well below this ("Speed" 0.32,
                          # "Decent Sharp Eyes" 0.39), so they are left alone.


def _name_score(name):
    """The closest real line name, and how close it is."""
    low = [n.lower() for n in KNOWN_LINE_NAMES]
    best = max((difflib.SequenceMatcher(None, (name or "").lower(), k).ratio(), i)
               for i, k in enumerate(low))
    return best[0], KNOWN_LINE_NAMES[best[1]]


def line_band_key(crop, profile, line):
    """The binarised picture of one stat line, as a digest, plus the band
    itself. The tier icon is left out - the same text at a different tier is
    the same text. tools/build_line_templates.py uses this very function, so
    the templates it builds can never drift from what the app looks up."""
    w, h = crop.size
    top = profile.icon_y[0] + line * profile.line_step
    y0 = max(0, round(h * top) - 2)
    y1 = min(h, round(h * (top + profile.line_step)) + 1)
    x0 = round(w * profile.icon_x[1])
    if y1 - y0 < 4 or w - x0 < 10:
        return None, None
    band = crop.crop((x0, y0, w, y1))
    hsv = np.array(band.convert("HSV")).astype(int)
    ink = ((_stretched_value(hsv) > OCR_MASK_VALUE_MIN)
           & (hsv[..., 1] < OCR_MASK_SATURATION_MAX))
    if ink.sum() < 20:
        return None, None                      # an empty line
    return hashlib.blake2b(ink.tobytes(), digest_size=16).hexdigest(), band


def line_band_legacy_key(band):
    """The digest a table built before the brightness fix is keyed by.

    Those keys came off the raw brightness, so they only answer when the line
    is drawn as brightly as it was when it was learned. They are still worth
    trying: everything learned up to v1.32 is keyed this way, and no saved
    picture exists to work out the new key from, so dropping them would throw
    away 57 lines the app already knew."""
    hsv = np.array(band.convert("HSV")).astype(int)
    ink = (hsv[..., 2] > OCR_MASK_VALUE_MIN) & (hsv[..., 1] < OCR_MASK_SATURATION_MAX)
    if ink.sum() < 20:
        return None
    return hashlib.blake2b(ink.tobytes(), digest_size=16).hexdigest()


def _load_line_templates():
    """The shipped table plus anything this machine has learned since."""
    table = {}
    for path in (LINE_TEMPLATES_ASSET, LINE_TEMPLATES_FILE):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for geometry, entries in (data.get("lines") or {}).items():
            into = table.setdefault(geometry, {})
            for key, pair in entries.items():
                into[key] = (pair[0], pair[1])
    return table


def _snap_stat_name(name):
    """Pull an OCR'd stat name back onto the nearest real one ('Baoss Damage'
    -> 'Boss Damage'). Tesseract garbles a letter often enough that an
    otherwise perfect line would never match a goal. Only a close match is
    snapped, so an unknown line keeps the text that was actually read."""
    if name in KNOWN_LINE_NAMES:
        return name
    score, best = _name_score(name)
    return best if score >= NAME_SNAP_CUTOFF else name


# The stat abbreviations are a closed set: a short token that is not one of
# these did not come off the screen intact ("QEN", "CEs", "STF" were all seen).
SHORT_LINE_NAMES = ("STR", "DEX", "INT", "LUK", "DEF", "HP", "MP", "JUMP")


def _name_is_suspect(name):
    """A name that is nearly a real line but not quite - "Gtiax MP", "WNT",
    "QEN". It came out of a broken read, so nothing it says can be trusted."""
    if name in KNOWN_LINE_NAMES:
        return False
    plain = (name or "").strip()
    if len(plain) <= 4 and plain.replace(" ", "").isalpha() and plain.upper() not in SHORT_LINE_NAMES:
        return True                      # a three-letter line can only be a stat
    score, _best = _name_score(plain)
    return NAME_SUSPECT_CUTOFF <= score < NAME_SNAP_CUTOFF


def read_potential_lines(img, profile=None):
    """OCR the Potential card's stat lines out of a raw crop. Returns a list
    of (stat, value) like [("Max HP", "+120"), ("Max MP", "+60"), ("DEF",
    "+60")]; lines Tesseract garbles come back as (raw_text, None) rather
    than being dropped, so the UI can show what it saw."""
    # Scale so each stat line lands near ~30px tall - the block is three lines,
    # so target 3x that for the whole crop. Tesseract is fussy about this font's
    # "M" at in-between scales (2.5x/3.5x/4x misread it as "W"/"hl"), while 2x
    # and 3x read cleanly, so aim for the middle of the good range.
    profile = profile or active_cube_profile()
    scale = max(OCR_SCALE_MIN, min(profile.target_height / img.height, OCR_SCALE_MAX))
    big = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    proc, _ink = _ocr_mask(big)
    text = pytesseract.image_to_string(proc, config=POTENTIAL_OCR_CONFIG)
    out = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        m = POTENTIAL_LINE_RE.match(raw.replace(" ", ""))
        if m:
            # Tesseract drops the spaces ("MaxHP+120", "-2sec"); put them back
            stat = _snap_stat_name(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", m.group(1)))
            value = re.sub(r"(?<=\d)(?=[A-Za-z])", " ", m.group(2))
            if _percent_is_impossible(value):
                # No potential line in the game gives this much. The read is
                # broken (a fading panel turns "+10%" into "+101%"), so keep the
                # text but no value - a wrong number must never count as a hit.
                # Marked the same way as a line the tier table throws out, so it
                # is treated as doubtful and the panel is read again.
                out.append((f"?? {stat} {value}", None))
            else:
                out.append((stat, value))
        else:
            out.append((raw, None))
    return out


POTENTIAL_TARGET_RE = re.compile(r"^\s*(?:([+-]?\d+)\s*(%?)\s*([A-Za-z][A-Za-z ]*?)|([A-Za-z][A-Za-z ]*?)\s*\+?\s*(\d+)\s*(%?))\s*$")
POTENTIAL_TIER_WORD_RE = re.compile(r"\b(rare|epic|unique|legendary)\b", re.I)


def parse_potential_target(text):
    """Turn what the user typed into (stat_words, minimum, wants_percent,
    tier). Accepts "30% str", "str 30%", "str +30", "120 max hp", "max hp
    120", with an optional tier word anywhere ("unique 30% str"), or a
    tier on its own ("legendary" = stop as soon as the item is legendary,
    whatever the lines say). stat_words is a tuple of lowercase words that
    must ALL appear in the stat name on the line; tier is a lowercase tier
    name or None. Returns None if it can't be understood."""
    text = text or ""
    tier = None
    tm = POTENTIAL_TIER_WORD_RE.search(text)
    if tm:
        tier = tm.group(1).lower()
        text = text[:tm.start()] + text[tm.end():]
    if tier and not text.strip():
        return (), 0, False, tier
    m = POTENTIAL_TARGET_RE.match(text)
    if not m:
        return None
    if m.group(1) is not None:
        number, pct, stat = m.group(1), m.group(2), m.group(3)
    else:
        stat, number, pct = m.group(4), m.group(5), m.group(6)
    words = tuple(w for w in re.split(r"\s+", stat.strip().lower()) if w)
    if not words:
        return None
    return words, abs(int(number)), pct == "%", tier


def tier_satisfies(tier, wanted):
    """Is the read *tier* at least the *wanted* one? None wanted = no
    requirement; None read = unknown, never satisfies a requirement."""
    if wanted is None:
        return True
    if tier is None:
        return False
    return POTENTIAL_TIERS.index(tier) >= POTENTIAL_TIERS.index(wanted)


POTENTIAL_BASE_STATS = ("str", "dex", "int", "luk")


ALL_STATS_COUNTS = True   # Cubes tab checkbox: does an 'All Stats' line count toward STR/DEX/INT/LUK?


def potential_total_for(lines, tiers, target):
    """Sum of the lines that count toward *target* on this item. A line
    counts if its stat contains the target words - or it is 'All Stats'
    and the target is one of STR/DEX/INT/LUK, since All Stats adds to each
    of them - AND its unit matches AND (if the target names a tier) the
    line itself is at least that tier. So 12% LUK + 9% All Stats + 9% LUK
    is 30% LUK, and a rare 9% LUK line does not help a 'Unique+' target.
    Magnitude is summed so cooldowns (-2 sec, -1 sec) total 3."""
    words, _minimum, wants_pct, wanted_tier = target
    if not words:
        return 0
    counts_all_stats = ALL_STATS_COUNTS and len(words) == 1 and words[0] in POTENTIAL_BASE_STATS
    total = 0
    for line, tier in zip(lines, tiers):
        stat, value = line
        if value is None or not tier_satisfies(tier, wanted_tier):
            continue
        haystack = re.sub(r"\s+", " ", stat.lower())
        is_match = all(w in haystack for w in words)
        is_all_stats = counts_all_stats and "all" in haystack and "stat" in haystack
        if not (is_match or is_all_stats):
            continue
        m = POTENTIAL_VALUE_RE.fullmatch(value)
        if not m or ((m.group(3) or "") == "%") != wants_pct:
            continue
        total += int(m.group(2))
    return total


def _stat_words(name):
    return next((w for n, w, _u in POTENTIAL_STATS if n == name), None)


def _stat_unit(name):
    return next((u for n, _w, u in POTENTIAL_STATS if n == name), "%")


def _line_is_stat(line, words, unit="%"):
    """Does this OCR'd line belong to the stat with these match words, in
    the right unit? A flat 'Attack Power +32' is not the % stat of the
    same name. All Stats counts as any of STR/DEX/INT/LUK."""
    stat, value = line
    if value is None:
        return False
    m = POTENTIAL_VALUE_RE.fullmatch(value)
    if not m or (m.group(3) or "") != unit:
        return False
    haystack = re.sub(r"\s+", " ", stat.lower())
    if all(w in haystack for w in words):
        return True
    return (ALL_STATS_COUNTS and len(words) == 1 and words[0] in POTENTIAL_BASE_STATS
            and "all" in haystack and "stat" in haystack)


def _progress_rows(goal, lines, tiers, cp=None):
    """A goal's progress as [(text, met)] - one row per goal, so the display can
    highlight the one that is actually satisfied."""
    rows = getattr(goal, "progress_rows", None)
    if rows is not None:
        return rows(lines, tiers, cp)
    return [(goal.progress(lines, tiers, cp), bool(goal.check(lines, tiers, cp)))]


def _uses_cp(goal):
    """Does this target (or any goal inside it) need the Combat Power read?"""
    if isinstance(goal, CPGoal):
        return True
    inner = [goal.goal] if hasattr(goal, "goal") else getattr(goal, "goals", [])
    return any(_uses_cp(g) for g in inner)


def _min_legendary(goal):
    """Fewest legendary lines any satisfying roll must have. 0 when the goal
    doesn't care. Used to skip the OCR on a roll the tier colours already rule
    out - the colours cost 0.6 ms, a read costs 140 ms."""
    return getattr(goal, "min_legendary", lambda: 0)()


class TotalGoal:
    """Stop when the item's summed value for one stat reaches a minimum
    (the original mode). Carries the (words, minimum, wants_pct, None)
    tuple the matcher functions take."""
    def __init__(self, name, minimum, unit):
        self.name, self.minimum, self.unit = name, minimum, unit
        self.tuple = (_stat_words(name), minimum, unit == "%", None)

    def describe(self):
        return f"{self.name} >= {self.minimum}{self.unit if self.unit == '%' else ' ' + self.unit} (total)"

    @staticmethod
    def min_legendary():
        return 0

    def check(self, lines, tiers, cp=None):
        total = potential_total_for(lines, tiers, self.tuple)
        if total < self.minimum:
            return None
        u = self.unit if self.unit == "%" else " " + self.unit
        return f"{self.name} total {total}{u} (goal {self.minimum}{u})"

    def progress(self, lines, tiers, cp=None):
        total = potential_total_for(lines, tiers, self.tuple)
        u = self.unit if self.unit == "%" else " " + self.unit
        return f"{self.name.upper()} counted: {total}{u}  (need {self.minimum}{u})"


class ComboGoal:
    """Stop when at least *count* of the three lines belong to the chosen
    set of stats, in any mix - 'LUK' alone means LUK/All Stats lines;
    'Attack Power + Boss Damage' means lines that are either of those."""
    def __init__(self, names, count=3):
        self.names = list(names)
        self.count = max(1, min(3, int(count)))
        self.words = [(_stat_words(n), _stat_unit(n)) for n in self.names]

    def describe(self):
        return f"{self.count} of 3 lines are " + " / ".join(self.names)

    def _matching(self, lines):
        return [any(_line_is_stat(line, w, u) for w, u in self.words) for line in lines]

    @staticmethod
    def min_legendary():
        return 0

    def check(self, lines, tiers, cp=None):
        n = sum(self._matching(lines)[:3])
        return f"{n} of 3 lines are {' / '.join(self.names)}" if n >= self.count else None

    def progress(self, lines, tiers, cp=None):
        n = sum(self._matching(lines)[:3])
        return f"{n} of 3 lines are {' / '.join(self.names)}  (need {self.count})"


class PerStatGoal:
    """Stop when, for EVERY chosen stat, at least its own count of lines are
    that stat - '2 x Critical Damage + 1 x STR' needs two crit lines and a
    STR line on the same item. Each line is spent on one stat only, so
    the requirements can't overlap (an All Stats line satisfies whichever
    base stat still needs one)."""
    def __init__(self, needs):                 # {stat name: count}, counts >= 1
        self.needs = {n: max(1, min(3, int(c))) for n, c in needs.items() if int(c) > 0}
        self.words = {n: (_stat_words(n), _stat_unit(n)) for n in self.needs}

    def describe(self):
        return " + ".join(f"{c} x {n}" for n, c in self.needs.items())

    def _have(self, lines):
        """How many lines each stat gets, assigning each line once - exact
        matches first, then All Stats lines to whichever base stat is short.
        Also returns how many of each came from an All Stats line, so a hit
        can say so instead of looking like real STR lines."""
        have = {n: 0 for n in self.needs}
        from_all = {n: 0 for n in self.needs}
        free = list(lines[:3])
        for n, (w, u) in self.words.items():                 # exact stat name
            for line in list(free):
                if have[n] < self.needs[n] and _line_is_stat(line, w, u) and not _is_all_stats(line):
                    have[n] += 1
                    free.remove(line)
        for n, (w, u) in self.words.items():                 # All Stats fills remaining base-stat needs
            for line in list(free):
                if have[n] < self.needs[n] and _line_is_stat(line, w, u):
                    have[n] += 1
                    from_all[n] += 1
                    free.remove(line)
        return have, from_all

    @staticmethod
    def min_legendary():
        return 0

    def check(self, lines, tiers, cp=None):
        have, from_all = self._have(lines)
        if not all(have[n] >= c for n, c in self.needs.items()):
            return None
        parts = []
        for n, c in self.needs.items():
            via = from_all[n]
            parts.append(f"{c} x {n}" + (f" ({via} from All Stats)" if via else ""))
        return " + ".join(parts)

    def progress(self, lines, tiers, cp=None):
        have, _from_all = self._have(lines)
        return "  ".join(f"{n}: {have[n]}/{c}" for n, c in self.needs.items())


class CPGoal:
    """Stop when the card's Combat Power Change shows a '+<number>' - the
    Flames rule (any increase, however small). *cp* is that card's read: the
    '+<number>' string, or None for a negative / zero / unreadable box. Only
    the Bright Reset dialog has the box under each card."""
    @staticmethod
    def describe():
        return "Combat Power goes up"

    @staticmethod
    def min_legendary():
        return 0

    @staticmethod
    def check(lines, tiers, cp=None):
        return f"Combat Power {cp}" if cp else None

    @staticmethod
    def progress(lines, tiers, cp=None):
        return f"Combat Power {cp}" if cp else "Combat Power: no increase"


def _is_all_stats(line):
    h = re.sub(r"\s+", " ", (line[0] or "").lower())
    return "all" in h and "stat" in h


class LegendaryOnly:
    """Wrap a goal so the item must ALSO show at least *need* (2 or 3) of its
    three lines at legendary tier. It is a requirement on the item, not a
    filter on what counts: the goal still sees every line, so an item of
    13% + 10% + 10% STR is 33% whatever the tiers are - it simply has to carry
    the legendary lines as well. Set per goal; the others are unaffected."""
    def __init__(self, goal, need=3):
        self.goal = goal
        self.need = need

    def describe(self):
        return self.goal.describe() + (" (all 3 lines legendary)" if self.need >= 3
                                       else f" ({self.need}+ legendary lines)")

    def min_legendary(self):
        return max(self.need, _min_legendary(self.goal))

    def check(self, lines, tiers, cp=None):
        if sum(1 for t in tiers[:3] if t == "legendary") < self.need:
            return None
        return self.goal.check(lines, tiers, cp)

    def progress(self, lines, tiers, cp=None):
        n = sum(1 for t in tiers[:3] if t == "legendary")
        return self.goal.progress(lines, tiers, cp) + f"  [{n}/3 legendary, need {self.need}]"

    def progress_rows(self, lines, tiers, cp=None):
        return [(self.progress(lines, tiers, cp), bool(self.check(lines, tiers, cp)))]


class CombinedGoal:
    """Several goals joined by the OR / AND each one carries. AND binds tighter
    than OR: goals chained by AND form a group that must hold together, and the
    groups are alternatives - "A OR B AND C" is A OR (B AND C). *joins* holds
    one of "any" / "all" per gap."""
    def __init__(self, goals, joins=None):
        self.goals = list(goals)
        self.joins = list(joins or [])[:max(0, len(self.goals) - 1)]
        self.joins += ["any"] * (len(self.goals) - 1 - len(self.joins))

    def groups(self):
        """The goals split into AND-groups. Every goal in a group must hold;
        any one group holding is enough. Within a group the strictest legendary
        setting wins - the goals have to hold on the SAME roll, so they are all
        judged on the same lines instead of each one seeing a different item."""
        out = [[self.goals[0]]]
        for op, g in zip(self.joins, self.goals[1:]):
            if op == "all":
                out[-1].append(g)
            else:
                out.append([g])
        return out

    def describe(self):
        groups = self.groups()
        parts = []
        for grp in groups:
            text = "  AND  ".join(g.describe() for g in grp)
            # Brackets round a group of ANDs, so what holds together is visible.
            parts.append(f"({text})" if len(grp) > 1 and len(groups) > 1 else text)
        return "  OR  ".join(parts)

    def min_legendary(self):
        """Every goal in a group must hold (so the group needs the strictest of
        them); any group will do (so the target needs the easiest group)."""
        return min(max(_min_legendary(g) for g in grp) for grp in self.groups())

    def check(self, lines, tiers, cp=None):
        # A group holds only if every goal in it does; any group holding is a hit.
        met = []
        for grp in self.groups():
            found = [g.check(lines, tiers, cp) for g in grp]
            if all(found):
                met.extend(found)
        # Name every goal that was met - "why did it stop" is exactly what the
        # ping has to answer.
        return "  +  ".join(met) if met else None

    def progress(self, lines, tiers, cp=None):
        return "\n\u2192 ".join(text for text, _met in self.progress_rows(lines, tiers, cp))

    def progress_rows(self, lines, tiers, cp=None):
        """One row per goal, each saying whether it is met, with brackets round
        a group of ANDs so it is clear which have to hold together. A goal only
        counts as met when its whole group is - half an AND is not a match."""
        groups = self.groups()
        out = []
        for i, grp in enumerate(groups):
            if i:
                out.append(("OR", False))
            whole_group = all(g.check(lines, tiers, cp) for g in grp)
            for k, g in enumerate(grp):
                met = bool(g.check(lines, tiers, cp)) and whole_group
                if len(grp) > 1 and len(groups) > 1:
                    lead = "  ( " if k == 0 else "  AND "
                    tail = " )" if k == len(grp) - 1 else ""
                    out.append((lead + g.progress(lines, tiers, cp) + tail, met))
                else:
                    out.append((("AND  " if k else "") + g.progress(lines, tiers, cp), met))
        return out


def line_matches_target(line, target):
    """Does one OCR'd (stat, value) line satisfy a parsed target? The stat
    must contain every target word ("str" matches "STR" and "str" lines
    only - "All Stats" does not contain "str", so it is not a match), the
    value must be a positive number at least the minimum, and % must agree
    (a flat "+30" does not satisfy "30%", and vice versa)."""
    stat, value = line
    if value is None:
        return False
    words, minimum, wants_pct, _tier = target
    if not words:
        return False                  # tier-only target: lines never satisfy it, the tier does
    haystack = re.sub(r"\s+", " ", stat.lower())
    if not all(w in haystack for w in words):
        return False
    m = POTENTIAL_VALUE_RE.fullmatch(value)
    if not m:
        return False
    # Magnitude, so "Skill Cooldowns -2 sec" satisfies a target of "2 skill
    # cooldowns" - for that stat more negative is better and the sign is the
    # game's, not the user's.
    return int(m.group(2)) >= minimum and ((m.group(3) or "") == "%") == wants_pct


def total_potential_lines(lines):
    """Sum the read lines by stat, keeping % and flat values apart, in first-
    seen order: [("STR","+12%"),("STR","+9%"),("LUK","+9%")] ->
    [("STR","+21%"),("LUK","+9%")]. Stat names are compared case-
    insensitively with whitespace collapsed, so "Max HP" and "MAX HP" add."""
    totals = {}
    for stat, value in lines:
        m = POTENTIAL_VALUE_RE.fullmatch(value or "")
        if not m:
            continue
        unit = m.group(3) or ""
        key = (re.sub(r"\s+", " ", stat.strip().upper()), unit)
        totals[key] = totals.get(key, 0) + int(m.group(1) + m.group(2))
    return [(stat, f"{n:+d}{unit if unit == '%' else (' ' + unit if unit else '')}")
            for (stat, unit), n in totals.items()]


def _read_app_version() -> str:
    """Release tag baked in by the release workflow (it overwrites
    assets/version.txt with the tag before building); 'dev' when running
    from source or a local build. Shown in the window title so a screenshot
    or a bug report says which build it came from without anyone asking."""
    try:
        return (Path(__file__).parent / "assets" / "version.txt").read_text(encoding="utf-8").strip() or "dev"
    except Exception:
        return "dev"


APP_VERSION = _read_app_version()
TEMPLATE_GLYPH_SIZE   = (28, 40)   # (w, h) every glyph is resized to before comparison — must match
                                   # whatever size the templates in DIGIT_TEMPLATE_PATH were built at
TEMPLATE_MIN_WIDTH    = 6          # discard thinner blobs as noise (e.g. a stray panel-border line)
TEMPLATE_GAP_RATIO    = 2.5        # a glyph-to-glyph gap wider than this multiple of the median glyph
                                   # width marks a new number, not a new character — needed since a
                                   # wide auto-locate box can span multiple AFTER panels (Reset x3) at
                                   # once, each with its own number
TEMPLATE_MATCH_MIN_SCORE = 0.5     # cv2.TM_CCOEFF_NORMED score below this = not confident enough;
                                   # triggers the Tesseract fallback for that one read instead of
                                   # trusting a shaky template match
TEMPLATE_PLUS_MIN_SCORE  = 0.7     # threshold for _is_plus_sign specifically — measured directly:
                                   # real '+' glyphs score ~1.0, every digit and '-' sample score
                                   # <= 0.4, so this has a wide, confirmed margin on both sides
TEMPLATE_MIN_RUN_BOXES   = 2       # a run of a single blob can never be a "+<number>" (PLUS_NUMBER_RE
                                   # needs a sign plus at least two more characters), so it is junk to
                                   # skip rather than a number to puzzle over — see
                                   # classify_number_via_templates for why that distinction mattered:
                                   # the app photographs its own overlay border, whose bottom edge the
                                   # LANCZOS upscale in preprocess_for_ocr blends into a mask-passing
                                   # grey smudge at the right-hand edge of the frame. Measured on real
                                   # play data: that one smudge was forcing the Tesseract fallback on
                                   # 141 of 141 negative rolls in a single session (~128ms each,
                                   # against ~0.3ms for a clean template read).
TEMPLATE_SIGN_MAX_HEIGHT_FRAC = 0.5  # a glyph taller than this fraction of the text band is a DIGIT,
                                   # not a sign — measured across real captures with no overlap:
                                   # '-' spans 0.10 of the band, '+' 0.33, digits 0.72-0.87. Used by
                                   # _classify_number_run to tell "this number is negative" apart from
                                   # "this number's sign is missing from the crop", which look
                                   # identical to _is_plus_sign but must not be treated the same.


def _load_digit_templates():
    try:
        data = np.load(DIGIT_TEMPLATE_PATH)
        key_for = {"+": "plus", "-": "minus"}
        return {cls: data[key_for.get(cls, cls)] for cls in data["class_names"]}
    except Exception as e:
        print(f"  [warning] Digit templates unavailable, falling back to Tesseract only: {e}", flush=True)
        return None


DIGIT_TEMPLATES = _load_digit_templates()


def _pack_templates(templates):
    """Flatten every stored reference glyph into one row of a single matrix,
    zero-meaned and unit-normalised, so that matching a glyph against ALL
    370 of them is one matrix-vector product instead of 370 separate
    cv2.matchTemplate calls. This is exactly the same number, not an
    approximation: TM_CCOEFF_NORMED between two images of equal size IS the
    dot product of their zero-mean, unit-norm flattenings, and the scores
    agree with cv2's to within 3e-6 across every real glyph checked.
    Measured per glyph: 9.3ms -> 0.07ms for digit classification, 1.6ms ->
    0.06ms for the '+' check — and the '+' check runs on every frame that
    has any glyphs in it at all, so this is a ~50ms cut off the one read
    that matters most, the frame where the popup first appears."""
    classes, rows = [], []
    for cls, samples in templates.items():
        for sample in samples:
            v = sample.astype("float32").ravel()
            v -= v.mean()
            norm = np.linalg.norm(v)
            rows.append(v / norm if norm else v)
            classes.append(str(cls))
    classes = np.array(classes)
    return {
        "classes": classes,
        "matrix": np.ascontiguousarray(np.stack(rows)),
        "is_plus": classes == "+",
        "is_digit": ~np.isin(classes, ("+", "-")),
    }


_TEMPLATE_PACK = _pack_templates(DIGIT_TEMPLATES) if DIGIT_TEMPLATES else None


def _template_scores(glyph_arr):
    """TM_CCOEFF_NORMED of *glyph_arr* against every packed template at
    once — see _pack_templates. A flat (zero-variance) glyph scores 0
    everywhere, matching cv2's behaviour for the same input."""
    v = _resize_for_template(glyph_arr).astype("float32").ravel()
    v -= v.mean()
    norm = np.linalg.norm(v)
    if norm:
        v /= norm
    return _TEMPLATE_PACK["matrix"] @ v


def _segment_glyph_boxes(mask_img: Image.Image):
    """Column-gap segmentation: return (x0, x1, y0, y1) boxes for each ink
    blob in *mask_img*, left to right, dropping anything too thin to be a
    real character (see TEMPLATE_MIN_WIDTH)."""
    arr = np.array(mask_img)
    ink_cols = (arr < 128).any(axis=0)
    spans = []
    start = None
    for x, has_ink in enumerate(ink_cols):
        if has_ink and start is None:
            start = x
        elif not has_ink and start is not None:
            spans.append((start, x))
            start = None
    if start is not None:
        spans.append((start, len(ink_cols)))

    boxes = []
    for x0, x1 in spans:
        if x1 - x0 < TEMPLATE_MIN_WIDTH:
            continue
        ink_rows = np.where((arr[:, x0:x1] < 128).any(axis=1))[0]
        if len(ink_rows) == 0:
            continue
        boxes.append((x0, x1, int(ink_rows.min()), int(ink_rows.max()) + 1))
    return boxes


def _is_comma_box(box, img_height) -> bool:
    """A comma sits low and short; digits/signs span much more of the row
    height. Commas are recognized this way, by position, rather than
    template-matched — reinserted programmatically from digit count instead
    (see _classify_number_run) — since it's a small, easily-confused glyph
    that isn't actually needed to read the number's value."""
    _x0, _x1, y0, y1 = box
    return (y1 - y0) < img_height * 0.35 and y1 / img_height > 0.7


def _resize_for_template(glyph_arr, size=TEMPLATE_GLYPH_SIZE):
    """Area (box) resampling is for shrinking and gives corrupted results
    when used to enlarge a small image — confirmed directly: a minus sign's
    natural ~4px-tall crop, stretched to the 40px template height with area
    resampling, produced a solid corrupted blob instead of a stretched bar,
    which then wrongly out-scored real digits during classification. Digits
    are close enough to the target size that this mostly didn't show up for
    them, but it must still be handled correctly in general — box only when
    actually shrinking, bilinear when enlarging.

    Done with PIL rather than cv2 so this hot path (every glyph of every
    read) doesn't need cv2 loaded at all — see _load_cv2 for why that
    matters. PIL's BOX/BILINEAR reproduce cv2's INTER_AREA/INTER_LINEAR
    closely enough that classification agreed on 496/496 real glyphs."""
    h, w = glyph_arr.shape[:2]
    dst_w, dst_h = size
    method = Image.BOX if (h >= dst_h and w >= dst_w) else Image.BILINEAR
    return np.asarray(Image.fromarray(glyph_arr).resize(size, method))


def _is_plus_sign(glyph_arr, threshold=TEMPLATE_PLUS_MIN_SCORE) -> bool:
    """Whether this glyph matches the '+' template class — checked as its
    own yes/no question rather than as one class among many (see
    _classify_number_run for why: detection only ever needs to know
    whether a result is positive, never what a negative sign actually
    looks like, and a genuine '-' reference has no equivalent to '+''s
    confirmed-hit verification). Measured directly: real '+' glyphs score
    ~1.0 here, every digit and the (unverified) '-' samples score <= 0.4,
    so this threshold has a wide, confirmed margin on both sides."""
    scores = _template_scores(glyph_arr)
    return float(scores[_TEMPLATE_PACK["is_plus"]].max()) >= threshold


def _classify_digit(glyph_arr):
    """Best-matching digit class (0-9 only — '+'/'-' are handled by
    _is_plus_sign, not here) + score, against every stored reference sample
    of every digit class."""
    scores = np.where(_TEMPLATE_PACK["is_digit"], _template_scores(glyph_arr), -np.inf)
    best = int(np.argmax(scores))
    if not np.isfinite(scores[best]):
        return None, -1.0                  # no digit templates loaded at all
    return str(_TEMPLATE_PACK["classes"][best]), float(scores[best])


def _split_into_number_runs(glyph_boxes):
    """Group glyph boxes into separate runs whenever the gap to the next
    one is much wider than a typical within-number gap — see
    TEMPLATE_GAP_RATIO."""
    if not glyph_boxes:
        return []
    widths = sorted(x1 - x0 for x0, x1, _y0, _y1 in glyph_boxes)
    gap_threshold = widths[len(widths) // 2] * TEMPLATE_GAP_RATIO
    runs = [[glyph_boxes[0]]]
    for prev_box, box in zip(glyph_boxes, glyph_boxes[1:]):
        if box[0] - prev_box[1] > gap_threshold:
            runs.append([])
        runs[-1].append(box)
    return runs


def _classify_number_run(run_boxes, mask_arr, img_height):
    """Classify one run of glyph boxes (already known to belong to a single
    number). Returns (value, confident):
      - (None, True): the sign confidently does NOT match '+' — a fast,
        confident "not a hit" that skips classifying the remaining digits
        entirely, since detection only ever needs to know whether a result
        is positive, never what a negative value actually reads as.
      - ("+<number>", True): the sign confidently matches '+' and every
        digit after it also classified confidently.
      - (None, False): genuine ambiguity (the sign is missing, or the sign
        or a digit didn't classify confidently) — the caller should fall
        back to Tesseract for this one read rather than trust a shaky
        result."""
    content_boxes = [b for b in run_boxes if not _is_comma_box(b, img_height)]
    if not content_boxes:
        return None, True     # nothing but commas: no number here, and nothing ambiguous about that
    x0, x1, y0, y1 = content_boxes[0]
    if not _is_plus_sign(mask_arr[y0:y1, x0:x1]):
        # "Not a '+'" is only a confident no-hit if this glyph is a SIGN at all.
        # A digit-height first glyph means the crop starts partway into the number
        # and the sign is missing — a positive value whose '+' got clipped looks
        # exactly like a negative one here. Reporting a confident "not a hit" for
        # that (as this did before) silently drops a real detection: no beep, no
        # Tesseract fallback, and no debug capture either, so the miss leaves no
        # trace anywhere to find it by later. Reproduced on 57 of 57 confirmed
        # hits by cropping the '+' off. Tesseract's own known weakness on this
        # font is dropping the leading '+' too, so the fallback is not guaranteed
        # to save it — but an uncertain read beats a silent one.
        if (y1 - y0) / img_height > TEMPLATE_SIGN_MAX_HEIGHT_FRAC:
            return None, False
        return None, True

    digits = []
    for box in content_boxes[1:]:
        x0, x1, y0, y1 = box
        cls, score = _classify_digit(mask_arr[y0:y1, x0:x1])
        if cls is None or score < TEMPLATE_MATCH_MIN_SCORE:
            return None, False
        digits.append(cls)
    if not digits:
        return None, False

    grouped = []
    for i, digit in enumerate(reversed(digits)):
        if i and i % 3 == 0:
            grouped.append(",")
        grouped.append(digit)
    return "+" + "".join(reversed(grouped)), True


def classify_number_via_templates(mask_img: Image.Image):
    """Try to read a "+<number>" out of *mask_img* using template matching.
    Returns (value_or_None, confident). confident=True means the result can
    be trusted outright with no need to also run Tesseract on this frame —
    true when a frame is confidently empty (zero glyphs found at all, the
    common case while idly watching for a popup), when a run's sign
    confidently isn't '+' (a negative/bad result — see
    _classify_number_run), and when a positive number was cleanly
    classified end to end. This is what keeps this fast rather than paying
    for both methods on every single read: an idle frame resolves near-
    instantly, a negative result stops at the sign check, and a real hit
    skips Tesseract entirely. confident=False only when
    segmentation/classification couldn't resolve a run cleanly (e.g.
    touching digits), so the caller should fall back to Tesseract for just
    that one read."""
    if not DIGIT_TEMPLATES:
        return None, False
    boxes = _segment_glyph_boxes(mask_img)
    if not boxes:
        return None, True
    mask_arr = np.array(mask_img)
    for run in _split_into_number_runs(boxes):
        # Every run gets a vote here, and a single "not confident" vote sends the
        # whole frame to Tesseract — so a run that cannot possibly hold a number
        # must be skipped outright rather than allowed to report ambiguity about
        # itself. See TEMPLATE_MIN_RUN_BOXES: one speck of border smudge in the
        # corner of the frame used to overrule the number run's own confident
        # verdict and cost a full Tesseract read on every single negative roll.
        if len(run) < TEMPLATE_MIN_RUN_BOXES:
            continue
        value, confident = _classify_number_run(run, mask_arr, mask_img.height)
        if not confident:
            return None, False
        if value is not None:
            return value, True
    return None, True


def _trim_to_text_band(mask_img: Image.Image, min_ink_frac=0.03, min_gap_rows=3, pad=4) -> Image.Image:
    """Keep only the tallest contiguous run of rows with enough ink to be a
    real text line, discarding anything separated from it by a mostly-blank
    gap. Confirmed against a real missed detection (see
    debug_captures/miss_20260914_232542_*.png): the auto-locate box's
    vertical padding (added earlier so it wouldn't clip digit tops/bottoms)
    was, in live gameplay, also catching a band of background texture below
    the actual number. That noise threw off Tesseract's layout analysis
    enough to make it drop the leading '+' entirely — cropping the noise
    out fixed it completely (confirmed: same image read as '+518,721'
    instead of '518,721' once the band below was removed)."""
    arr = np.array(mask_img)
    has_ink = (arr < 128).mean(axis=1) > min_ink_frac
    runs = []
    start, gap = None, 0
    for i, ink in enumerate(has_ink):
        if ink:
            if start is None:
                start = i
            gap = 0
        elif start is not None:
            gap += 1
            if gap > min_gap_rows:
                runs.append((start, i - gap))
                start = None
    if start is not None:
        runs.append((start, len(has_ink) - 1))
    if not runs:
        return mask_img
    top, bottom = max(runs, key=lambda r: r[1] - r[0])
    top = max(0, top - pad)
    bottom = min(arr.shape[0], bottom + pad + 1)
    return mask_img.crop((0, top, arr.shape[1], bottom))


def preprocess_for_ocr(img: Image.Image) -> Image.Image:
    """Upscale, then isolate the digits by color instead of just converting
    to plain grayscale — see OCR_MASK_VALUE_MIN/OCR_MASK_SATURATION_MAX for
    why that matters a lot for OCR reliability here. Scales toward
    OCR_TARGET_HEIGHT rather than a fixed multiplier, so a larger raw region
    (e.g. from a higher screen resolution) doesn't balloon processing time —
    see OCR_TARGET_HEIGHT for why that matters too. Finally trims to just
    the digit line — see _trim_to_text_band for why that matters too."""
    scale = OCR_TARGET_HEIGHT / img.height
    scale = max(OCR_SCALE_MIN, min(scale, OCR_SCALE_MAX))
    big = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    hsv = np.array(big.convert("HSV"))
    saturation, value = hsv[..., 1].astype(int), hsv[..., 2].astype(int)
    is_digit_ink = (value > OCR_MASK_VALUE_MIN) & (saturation < OCR_MASK_SATURATION_MAX)
    black_on_white = np.where(is_digit_ink, 0, 255).astype("uint8")
    return _trim_to_text_band(Image.fromarray(black_on_white, mode="L"))


_OCR_POOL = ThreadPoolExecutor(max_workers=4)   # Tesseract runs are subprocesses: they overlap fully


def _grab(region, sct=None) -> Image.Image:
    """Screenshot *region* = (left, top, w, h). Pass a reused mss instance via
    *sct* in a hot loop — creating one per call adds needless overhead."""
    left, top, w, h = (int(v) for v in region)
    box = {"left": left, "top": top, "width": w, "height": h}
    if sct is not None:
        raw = sct.grab(box)
    else:
        with mss.MSS() as s:
            raw = s.grab(box)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


_last_debug_capture = 0.0


def _maybe_save_debug_capture(raw_img, mask_img):
    """See DEBUG_CAPTURE_DIR above. Best-effort only — a failure to save a
    debug image must never break actual detection."""
    global _last_debug_capture
    now = time.perf_counter()
    if now - _last_debug_capture < DEBUG_CAPTURE_COOLDOWN:
        return
    _last_debug_capture = now
    try:
        DEBUG_CAPTURE_DIR.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        raw_img.save(DEBUG_CAPTURE_DIR / f"miss_{stamp}_raw.png")
        mask_img.save(DEBUG_CAPTURE_DIR / f"miss_{stamp}_mask.png")
    except Exception:
        pass


def save_success_capture(raw_img, value):
    """Companion to _maybe_save_debug_capture — misses alone don't teach
    anything without knowing what a correct read looks like too. Saves a
    CONFIRMED detection's raw crop labeled with the value that was read, so
    there's a growing set of known-correct examples to compare misses
    against (and eventually build digit templates from, not just diagnose
    failures). Not rate-limited: confirmed detections are already
    inherently infrequent — gated by the reset gameplay loop itself — so
    there's no flood risk here the way there is for the miss heuristic."""
    try:
        DEBUG_CAPTURE_DIR.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_value = value.replace(",", "")   # commas are awkward in filenames on some tools/OSes
        raw_img.save(DEBUG_CAPTURE_DIR / f"hit_{stamp}_{safe_value}.png")
    except Exception:
        pass


def read_delta(region, sct=None) -> tuple[str | None, Image.Image]:
    """Screenshot *region* and return (first "+<number>" match or None, the
    raw crop that produced it). The raw crop is returned alongside the
    value — not re-grabbed later by a caller that wants to log/save it —
    because a second, later screenshot can show something different if
    anything on screen changed in between, however briefly; a real
    confirmed detection got logged with a saved image of a completely
    different, mismatched number this way before this was fixed to return
    the actual source frame instead. When OCR produces text with digits in
    it that still doesn't parse as a "+<number>" — the likely signature of
    a real popup that OCR misread rather than plain empty background — the
    frame is saved via _maybe_save_debug_capture() for later recalibration.
    Tries template matching first (see classify_number_via_templates) and
    only falls back to Tesseract for a read it couldn't confidently
    resolve."""
    img = _grab(region, sct=sct)
    return read_delta_from_image(img), img


def read_delta_from_image(img: Image.Image, save_debug=True) -> str | None:
    """The actual read, split out from read_delta() so the startup capture
    re-check (see check_pending_captures) scores saved frames through the
    exact same path live detection uses — a re-check that reimplemented the
    read would drift from the real one and start reporting on code that
    isn't running.

    save_debug=False is not optional for that caller but load-bearing: this
    function saves garbled frames via _maybe_save_debug_capture(), so
    letting it fire while re-reading saved captures would have every
    unreadable capture spawn a fresh copy of itself, which the next launch
    would then re-check and copy again."""
    proc = preprocess_for_ocr(img)

    value, confident = classify_number_via_templates(proc)
    if confident:
        return value

    text = pytesseract.image_to_string(proc, config=OCR_CONFIG)
    cleaned = text.replace(" ", "")
    m = PLUS_NUMBER_RE.search(cleaned)
    if not m and save_debug and re.search(r'\d{2,}', cleaned):
        _maybe_save_debug_capture(img, proc)
    return m.group(0) if m else None


def _load_check_ledger() -> dict:
    """See CAPTURE_CHECK_LEDGER. A missing or corrupt ledger is treated as an
    empty one rather than an error — the worst case is re-checking captures
    that were already judged, which costs time and changes nothing, while
    refusing to start would take the app down over a side feature."""
    try:
        data = json.loads(CAPTURE_CHECK_LEDGER.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("checked"), dict):
            return data
    except Exception:
        pass
    return {"cutoff": CAPTURE_CHECK_CUTOFF, "runs": [], "checked": {}}


def _save_check_ledger(ledger: dict):
    try:
        DEBUG_CAPTURE_DIR.mkdir(exist_ok=True)
        CAPTURE_CHECK_LEDGER.write_text(json.dumps(ledger, indent=1), encoding="utf-8")
    except Exception:
        pass


def _pending_captures(ledger: dict) -> list:
    """Captures stamped on/after CAPTURE_CHECK_CUTOFF that the ledger hasn't
    judged yet — in practice the ones the previous run produced, since every
    launch clears its own backlog. Sorted by name, which for these filenames
    is chronological."""
    try:
        names = sorted(p.name for p in DEBUG_CAPTURE_DIR.glob("*.png"))
    except Exception:
        return []
    pending = []
    for name in names:
        if name in ledger["checked"] or name in KNOWN_BAD_CAPTURES:
            continue
        m = HIT_CAPTURE_RE.match(name) or MISS_CAPTURE_RE.match(name)
        if m and m.group(1) >= CAPTURE_CHECK_CUTOFF:
            pending.append(name)
    return pending


def check_pending_captures(on_progress=None) -> dict:
    """Re-read every not-yet-judged capture with the current pipeline and
    record what it now says. Returns a summary dict of the counts below.

    hit_*.png files are scored, because the value in the filename is a
    confirmed read: matching it is 'correct', reading something else or
    nothing at all is a regression worth knowing about. miss_*_raw.png files
    have no such label — nobody ever recorded what they should have said —
    so they are only split into 'recovered' (the current code finds a
    +<number> where the code at capture time found nothing) and 'still
    unread', which is the number that should fall as the classifier
    improves."""
    ledger = _load_check_ledger()
    pending = _pending_captures(ledger)
    summary = {"checked": 0, "hit_correct": 0, "hit_wrong": 0,
               "miss_recovered": 0, "miss_unread": 0, "unreadable": 0,
               "pending": len(pending)}
    if not pending:
        return summary

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for i, name in enumerate(pending, 1):
        hit = HIT_CAPTURE_RE.match(name)
        try:
            with Image.open(DEBUG_CAPTURE_DIR / name) as img:
                read = read_delta_from_image(img.convert("RGB"), save_debug=False)
        except Exception:
            # A capture that can't even be opened (half-written when the last run
            # was killed, say) gets marked so it isn't retried every launch forever.
            ledger["checked"][name] = {"error": "unreadable", "at": stamp}
            summary["unreadable"] += 1
            summary["checked"] += 1
            continue

        entry = {"read": read, "at": stamp}
        if hit:
            # The filename strips commas (see save_success_capture) but the
            # classifier groups them back in, so compare without them.
            expected = hit.group(2)
            entry["expected"] = expected
            entry["ok"] = bool(read) and read.replace(",", "") == expected
            summary["hit_correct" if entry["ok"] else "hit_wrong"] += 1
        else:
            entry["recovered"] = read is not None
            summary["miss_recovered" if read else "miss_unread"] += 1

        ledger["checked"][name] = entry
        summary["checked"] += 1
        if on_progress:
            on_progress(i, len(pending))
        if summary["checked"] % CAPTURE_CHECK_FLUSH == 0:
            _save_check_ledger(ledger)
        time.sleep(CAPTURE_CHECK_YIELD)

    ledger["cutoff"] = CAPTURE_CHECK_CUTOFF
    ledger.setdefault("runs", []).append({"at": stamp, **summary})
    _save_check_ledger(ledger)
    return summary


def format_check_summary(s: dict) -> str:
    if not s["checked"]:
        return "  Capture re-check: nothing new since the last run."
    parts = [f"{s['checked']} new capture(s) re-read"]
    if s["hit_correct"] or s["hit_wrong"]:
        parts.append(f"confirmed hits: {s['hit_correct']} still correct, {s['hit_wrong']} now wrong")
    if s["miss_recovered"] or s["miss_unread"]:
        parts.append(f"misses: {s['miss_recovered']} now readable, {s['miss_unread']} still unread")
    if s["unreadable"]:
        parts.append(f"{s['unreadable']} unreadable file(s)")
    return "  Capture re-check: " + "; ".join(parts) + "."


def start_capture_check(on_done=None):
    """Kick the re-check off on a daemon thread at startup. Deliberately not
    blocking: the first launch after this shipped has a backlog of thousands
    of images (~24ms each) to work through, and making the app unusable for a
    minute and a half to grade old screenshots would be a bad trade for a
    diagnostic. Later launches only see their predecessor's captures, so this
    normally finishes in seconds. Daemon so closing the app doesn't wait for
    it — the ledger is flushed as it goes, so a partial scan is not lost."""
    def _run():
        try:
            summary = check_pending_captures()
        except Exception as exc:          # never let a diagnostic take detection down
            print(f"  Capture re-check failed: {exc}")
            return
        print(format_check_summary(summary))
        if on_done:
            on_done(summary)

    threading.Thread(target=_run, daemon=True, name="capture-check").start()


def smooth_move_to(target_x, target_y, duration=AUTOLOCATE_MOVE_DURATION, steps=AUTOLOCATE_MOVE_STEPS,
                    jitter_px=AUTOLOCATE_MOVE_JITTER_PX):
    """Glide the cursor to (target_x, target_y) instead of teleporting —
    pydirectinput.moveTo's own duration/tween arguments are accepted but
    silently ignored (its implementation always jumps instantly), so this is
    done by hand: ease-in-out timing (slow to start, fastest in the middle,
    slow to settle) plus a little random sideways wobble off the straight
    line — shrinking to zero as it nears the target so it still lands
    precisely — reads as a human hand rather than a robotic slide."""
    start_x, start_y = pydirectinput.position()
    dx, dy = target_x - start_x, target_y - start_y
    dist = math.hypot(dx, dy)
    perp_x, perp_y = (-dy / dist, dx / dist) if dist > 0 else (0.0, 0.0)
    for i in range(1, steps + 1):
        t = i / steps
        eased = (1 - math.cos(math.pi * t)) / 2
        wobble = random.uniform(-1, 1) * jitter_px * (1 - t)
        x = round(start_x + dx * eased + perp_x * wobble)
        y = round(start_y + dy * eased + perp_y * wobble)
        pydirectinput.moveTo(x, y)
        time.sleep(duration / steps)


def beep():
    system = platform.system()
    if system == "Windows":
        import winsound; winsound.Beep(1000, 300)
    elif system == "Darwin":
        import os; os.system("afplay /System/Library/Sounds/Ping.aiff")
    else:
        import os
        if os.system("paplay /usr/share/sounds/freedesktop/stereo/bell.oga 2>/dev/null") != 0:
            print("\a", end="", flush=True)

# ── Region persistence ──────────────────────────────────────────────────────

def save_region(region: tuple):
    with open(REGION_FILE, "w") as f:
        json.dump({"region": list(region)}, f)


def load_region() -> tuple | None:
    if REGION_FILE.exists():
        try:
            data = json.loads(REGION_FILE.read_text())
            r = tuple(data["region"])
            print(f"[region] Loaded saved region {r}", flush=True)
            return r
        except Exception:
            pass
    return None


MAPLE_PROCESS = "maplestory.exe"


def maple_window_rect():
    """The MapleStory client area as an mss monitor dict, in screen pixels -
    or None when the game isn't running / visible. Found by its process, not
    by what is drawn: a stream of someone else's game shows the very same
    dialog, and a picture search can't tell the two apart. Several game
    windows (multi-client): the largest one."""
    if os.name != "nt":
        return None
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    found = []

    def is_maple(hwnd):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
            return bool(ok) and os.path.basename(buf.value).lower() == MAPLE_PROCESS
        finally:
            kernel32.CloseHandle(handle)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd) and is_maple(hwnd):
            rect, corner = wintypes.RECT(), wintypes.POINT(0, 0)
            if user32.GetClientRect(hwnd, ctypes.byref(rect)) and user32.ClientToScreen(hwnd, ctypes.byref(corner)):
                if rect.right > 0 and rect.bottom > 0:
                    found.append({"left": corner.x, "top": corner.y, "width": rect.right, "height": rect.bottom})
        return True

    user32.EnumWindows(visit, 0)
    return max(found, key=lambda r: r["width"] * r["height"]) if found else None


def search_area(sct):
    """Where F7 looks: the MapleStory window clipped to the desktop, or the
    whole desktop when the game can't be found. Returns (area, is_maple)."""
    desktop = sct.monitors[0]
    game = maple_window_rect()
    if game:
        left, top = max(game["left"], desktop["left"]), max(game["top"], desktop["top"])
        right = min(game["left"] + game["width"], desktop["left"] + desktop["width"])
        bottom = min(game["top"] + game["height"], desktop["top"] + desktop["height"])
        if right - left > 50 and bottom - top > 50:
            return {"left": left, "top": top, "width": right - left, "height": bottom - top}, True
    return desktop, False


def default_region() -> tuple:
    """A harmless starting box for first launch (nothing saved yet), so the
    control window opens immediately instead of blocking behind a full-screen
    click-drag prompt — the user sets the real region afterward via 'Choose
    region' (F8) or 'Auto-locate' (F7), both of which stay inside the app."""
    with mss.MSS() as sct:
        desktop = sct.monitors[0]
    w, h = 200, 60
    x = desktop["left"] + (desktop["width"] - w) // 2
    y = desktop["top"] + (desktop["height"] - h) // 2
    return (x, y, w, h)

# ── Persistent overlay rectangle ────────────────────────────────────────────

_LOGO_CACHE = {}


def logo_photo(size, master):
    """ImageTk.PhotoImage of assets/logo.png at *size* px. The decode +
    LANCZOS resize is done once per size and cached (it was 58 ms of every
    Flames start, i.e. of every tab switch); only the cheap Tk handle is
    made per window."""
    if size not in _LOGO_CACHE:
        with Image.open(Path(__file__).parent / "assets" / "logo.png") as image:
            _LOGO_CACHE[size] = image.resize((size, size), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(_LOGO_CACHE[size], master=master)


def build_settings(host, discord, discord_flags, audio, log, on_change=None):
    """The Settings tab: which tabs post to Discord (plus the webhook), and
    the detection audio (mute, record a message, reset) shared by both tabs."""
    dialog = host.winfo_toplevel()
    body = tk.Frame(host, bg=UI_BG, padx=24, pady=8)
    body.pack(fill="x")

    card = OverlayApp._card(body)
    card.pack(fill="x")
    tk.Label(card, text="Discord alerts", fg=UI_TEXT, bg=UI_SURFACE, font=("Segoe UI", 12, "bold"),
             anchor="w").pack(fill="x", padx=16, pady=(12, 2))
    tk.Label(card, text="Post a server-channel mention (with a game screenshot) when a tab gets a hit.",
             fg=UI_MUTED, bg=UI_SURFACE, anchor="w", wraplength=420, justify="left").pack(fill="x", padx=16)
    row = tk.Frame(card, bg=UI_SURFACE)
    row.pack(fill="x", padx=16, pady=(8, 12))
    mode_vars = {}

    def apply_modes(*_):
        for key, var in mode_vars.items():
            discord_flags[key] = bool(var.get())
        save_discord_modes(discord_flags)
        want = any(discord_flags.values())
        if want != discord.enabled:
            try:
                if not discord.set_enabled(want) and want:
                    log("Set the Discord webhook and user ID first (button below).")
                    for var in mode_vars.values():
                        var.set(False)
                    for key in discord_flags:
                        discord_flags[key] = False
                    save_discord_modes(discord_flags)
            except OSError:
                log("Could not save Discord settings.")
        if on_change:
            on_change()

    for key, text in (("flames", "Flames"), ("cubes", "Cubes")):
        var = tk.BooleanVar(dialog, value=discord_flags[key] and discord.enabled)
        mode_vars[key] = var
        tk.Checkbutton(row, text=f"Alert on {text} hits", variable=var, command=apply_modes, bg=UI_SURFACE,
                       fg=UI_TEXT, selectcolor=UI_BG, activebackground=UI_SURFACE, activeforeground=UI_TEXT,
                       highlightthickness=0, font=("Segoe UI", 10, "bold"), cursor="hand2",
                       state="normal" if discord.supported else "disabled").pack(side="left", padx=(0, 16))
    OverlayApp._button(row, "Webhook & user ID...",
                       lambda: open_discord_settings(dialog, discord, log,
                                                     on_change=lambda: [v.set(False) for v in mode_vars.values()]),
                       UI_BUTTON, UI_TEXT).pack(side="right")

    card = OverlayApp._card(body)
    card.pack(fill="x", pady=(12, 0))
    tk.Label(card, text="Detection audio", fg=UI_TEXT, bg=UI_SURFACE, font=("Segoe UI", 12, "bold"),
             anchor="w").pack(fill="x", padx=16, pady=(12, 2))
    tk.Label(card, text="Plays on a hit in either tab. Record your own message or use the built-in beep. "
                        "F10 mutes/unmutes, F11 records, F12 resets to the beep.",
             fg=UI_MUTED, bg=UI_SURFACE, anchor="w", wraplength=420, justify="left").pack(fill="x", padx=16)
    row = tk.Frame(card, bg=UI_SURFACE)
    row.pack(fill="x", padx=16, pady=(8, 12))
    mute_var = tk.BooleanVar(dialog, value=audio.muted)
    tk.Checkbutton(row, text="Mute", variable=mute_var, command=lambda: audio.set_muted(mute_var.get()),
                   bg=UI_SURFACE, fg=UI_TEXT, selectcolor=UI_BG, activebackground=UI_SURFACE,
                   activeforeground=UI_TEXT, highlightthickness=0, font=("Segoe UI", 10, "bold"),
                   cursor="hand2").pack(side="left", padx=(0, 16))
    OverlayApp._button(row, "Record message", lambda: audio.alert.toggle(), UI_BUTTON, UI_TEXT).pack(side="left")
    OverlayApp._button(row, "Reset to beep", lambda: audio.alert.reset(), UI_BUTTON, UI_TEXT).pack(side="left", padx=(8, 0))
    OverlayApp._button(row, "Test", audio.play, UI_BUTTON, UI_TEXT).pack(side="left", padx=(8, 0))
    vol_row = tk.Frame(card, bg=UI_SURFACE)
    vol_row.pack(fill="x", padx=16, pady=(0, 12))
    tk.Label(vol_row, text="Volume", fg=UI_TEXT, bg=UI_SURFACE, font=("Segoe UI", 10, "bold")).pack(side="left", padx=(0, 10))
    vol_label = tk.Label(vol_row, text=f"{audio.volume}%", fg=UI_MUTED, bg=UI_SURFACE, width=5, anchor="e")
    vol_label.pack(side="right")
    vol_var = tk.IntVar(vol_row, value=audio.volume)

    def on_volume(value):
        audio.set_volume(value)
        vol_label.config(text=f"{audio.volume}%")
    tk.Scale(vol_row, from_=0, to=100, orient="horizontal", variable=vol_var, command=on_volume, showvalue=False,
             bg=UI_PRIMARY, fg=UI_TEXT, troughcolor=UI_BORDER, activebackground=UI_PRIMARY_ACTIVE, highlightthickness=0,
             borderwidth=0, sliderrelief="flat", sliderlength=18, length=260).pack(side="left", fill="x", expand=True)


def open_discord_settings(parent, discord, log, on_change=None):
    if not discord.supported:
        return
    current = discord.settings
    dialog = tk.Toplevel(parent)
    dialog.title("Discord settings")
    dialog.configure(bg=UI_BG)
    dialog.resizable(False, False)
    dialog.transient(parent)
    body = tk.Frame(dialog, bg=UI_BG, padx=20, pady=18)
    body.pack(fill="both", expand=True)
    tk.Label(body, text="Posts to a server channel, mentions one user, and can include game chat. It is not a DM.",
             bg=UI_BG, fg=UI_MUTED, justify="left", wraplength=420).pack(fill="x", pady=(0, 12))
    tk.Label(body, text="Webhook URL", bg=UI_BG, fg=UI_TEXT, anchor="w").pack(fill="x")
    webhook = tk.Entry(body, width=54, show="•")
    webhook.pack(fill="x", pady=(2, 8))
    webhook.insert(0, current.webhook_url if current else "")
    tk.Label(body, text="Discord user ID", bg=UI_BG, fg=UI_TEXT, anchor="w").pack(fill="x")
    user_id = tk.Entry(body, width=54)
    user_id.pack(fill="x", pady=(2, 4))
    user_id.insert(0, current.user_id if current else "")
    error = tk.Label(body, text="", bg=UI_BG, fg=UI_PRIMARY_ACTIVE, anchor="w")
    error.pack(fill="x", pady=(0, 8))
    buttons = tk.Frame(body, bg=UI_BG)
    buttons.pack()

    def save():
        try:
            discord.save_settings(webhook.get(), user_id.get())
        except ValueError as exc:
            error.config(text=str(exc))
            return
        except OSError:
            error.config(text="Could not save settings. Previous settings were kept.")
            return
        log("Discord settings saved.")
        dialog.destroy()

    def clear():
        try:
            discord.clear()
        except OSError:
            error.config(text="Could not clear settings.")
            return
        if on_change is not None:
            on_change()
        log("Discord settings cleared and disabled.")
        dialog.destroy()

    def test_alert():
        if discord.settings is None:
            error.config(text="Save valid settings before sending a test alert.")
            return
        if not discord.schedule("", test=True):
            error.config(text="A Discord alert is already pending.")

    OverlayApp._button(buttons, "Save", save, UI_PRIMARY, UI_BG).pack(side="left")
    OverlayApp._button(buttons, "Cancel", dialog.destroy, UI_BUTTON, UI_TEXT).pack(side="left", padx=8)
    OverlayApp._button(buttons, "Clear settings", clear, UI_BUTTON, UI_TEXT).pack(side="left")
    OverlayApp._button(buttons, "Send test alert", test_alert, UI_BUTTON, UI_TEXT).pack(side="left", padx=(8, 0))
    webhook.focus_set()


def build_header(parent, logo_image):
    """The app's header - logo, name, version, subtitle, accent rule. One
    header for the whole app: in the tabbed shell it sits above the tabs
    (run_app), and only the controls under it change per tab; when Flames
    runs standalone (host=None) it draws the same header itself."""
    header = tk.Frame(parent, bg=UI_BG)
    header.pack(fill="x", pady=(0, 14))
    tk.Label(header, image=logo_image, bg=UI_BG).pack(pady=(0, 10))
    heading = tk.Frame(header, bg=UI_BG)
    heading.pack()
    tk.Label(heading, text="MAPLE / TAPPER LOOKER", fg=UI_TEXT, bg=UI_BG,
             font=("Segoe UI", 16, "bold"), anchor="center").pack(fill="x")
    tk.Label(heading, text=f"version {APP_VERSION}", fg=UI_ACCENT, bg=UI_BG,
             font=("Segoe UI", 10, "bold"), anchor="center").pack(fill="x", pady=(2, 0))
    tk.Label(heading, text="OCR and input automation control", fg=UI_MUTED, bg=UI_BG,
             font=("Segoe UI", 10), anchor="center").pack(fill="x", pady=(4, 0))
    accent = tk.Frame(parent, bg=UI_BORDER, height=2)
    accent.pack(pady=(0, 18))
    tk.Frame(accent, bg=UI_PRIMARY, width=80, height=2).pack(side="left")
    tk.Frame(accent, bg=UI_ACCENT, width=40, height=2).pack(side="left")
    return header


class OverlayApp:
    """
    A violet detection box with a click-through center and four resize handles.
    F8 opens a new selection. A background thread reads the selected region.
    """
    BORDER      = 12
    COLOR       = UI_ACCENT
    COLOR_HIT   = UI_PRIMARY
    HANDLE_SIZE = 20
    MIN_SIZE    = 20

    def __init__(self, region: tuple, enter_spam: bool = True,
                 discord=None, discord_allowed=None, audio=None, mirror=None,
                 enter_hotkey: str = ENTER_HOTKEY,
                 enter_interval: float = ENTER_INTERVAL,
                 click_interval: float = CLICK_INTERVAL,
                 beep_hotkey: str = BEEP_HOTKEY,
                 min_read_gap: float = MIN_READ_GAP,
                 is_placeholder_region: bool = False):
        self.region      = list(region)   # [x, y, w, h] — mutable, moved/resized live
        self._is_placeholder_region = is_placeholder_region   # True until the user sets a real region
        self.status_text = "paused"
        self.hit          = False
        self._prev_hit    = False   # edge-detect found/not-found so beep+stop fires once per detection
        self.last_value    = None
        self.last_beep_time = 0.0
        self.min_read_gap  = min_read_gap
        self.root         = None
        self._canvas      = None
        self._rect_id     = None
        self._wave_ids    = []
        self._wave_phase  = 0.0
        self._handle_ids  = {}
        self._drag        = {}
        self._ocr_thread  = None
        self.overlay       = None
        self._status_label = None
        self._detail_label = None
        self._start_button = None
        self._mute_button = None
        self._record_button = None
        self._activity_list = None
        self._activity_pending = queue.SimpleQueue()
        self._activity_lines = []
        self._start_after = None
        self._ocr_available = True

        # Enter+Left-Click spam — starts OFF, F9 toggles it on; a detection
        # beeps once (unless muted) and turns it back off until F9 is pressed
        # again. OCR and detection audio run only while F9 is active.
        self.enter_spam_enabled = enter_spam
        self.enter_hotkey       = enter_hotkey
        self._reads             = 0            # OCR reads completed; the input thread waits on it
        self.resets             = 0            # box changes (= resets seen) since the last F9 start
        self.enter_interval     = enter_interval
        self.click_interval     = click_interval
        self.enter_on           = False
        self._activation        = 0
        self._lock_rect         = None   # active ClipCursor rect while enter_on is True, re-applied by _spam_loop
        self._running           = True
        self._spam_thread       = None

        # F10 mutes/unmutes the beep entirely — starts unmuted.
        self.beep_hotkey  = beep_hotkey
        # Audio is shared with Cubes and owned by the shell when hosted; standalone
        # Flames makes its own. beep_enabled mirrors the shared mute flag.
        self._mirror = mirror or (lambda line: None)     # the shell's combined Log tab
        self._audio = audio if audio is not None else SharedAudio(log=self._log)
        self.alert = self._audio.alert
        self.beep_enabled = not self._audio.muted
        self._audio_requests = queue.SimpleQueue()
        self._toggle_requests = queue.SimpleQueue()
        self._selection_requested = threading.Event()
        self._selector = None
        self._selecting = False
        self._region_revision = 0
        self._autolocate_requested = threading.Event()
        self._label_template_gray = None
        self._autolocate_available = True
        self._box_visible = True
        self._box_toggle_button = None
        self._activation_target = None
        # The notifier is normally shared and owned by the tabbed shell (run_app),
        # which also owns the per-tab on/off switches; standalone, make our own.
        self._owns_discord = discord is None
        self.discord = discord if discord is not None else DiscordNotifier(log=self._log)
        self._discord_allowed = discord_allowed if discord_allowed is not None else (lambda: True)
        self._discord_button = None
        self._discord_settings_button = None
        self._mute_var = None
        self._discord_var = None

    def _build_window(self, host=None):
        """Build the normal taskbar window plus the capture-safe screen overlay.
        With *host* (a frame inside the tabbed shell, see run_app) the Flames
        UI is built into that frame and the shell owns the window - title,
        icon, size, close button - so none of that is touched here."""
        if host is None:
            root = tk.Tk()
            root.title(f"Maple Tapper Looker {APP_VERSION}")
        else:
            root = host.winfo_toplevel()
        if host is None:
            self._logo_image = logo_photo(144, root)
            self._icon_image = logo_photo(256, root)
            root.iconphoto(True, self._icon_image)
            root.resizable(False, False)
            root.configure(bg=UI_BG)
            root.geometry("540x610")
            root.minsize(500, 560)
            root.protocol("WM_DELETE_WINDOW", self._quit)
            root.option_add("*Font", ("Segoe UI", 10))

        outer = tk.Frame(host if host is not None else root, bg=UI_BG, padx=24,
                         pady=20 if host is None else 8)
        outer.pack(side="left", fill="both", expand=True)
        bottom = tk.Frame(outer, bg=UI_BG)          # the Cubes-style control bar, pinned
        bottom.pack(side="bottom", fill="x")
        if host is None:
            build_header(outer, self._logo_image)

        status = self._card(outer)
        status.pack(fill="both", expand=True)
        self._status_label = tk.Label(status, text="PAUSED", fg=UI_PRIMARY, bg=UI_SURFACE,
                                      font=("Segoe UI", 15, "bold"), anchor="center")
        self._status_label.pack(fill="x", padx=16, pady=(14, 2))
        self._detail_label = tk.Label(status, text="Press Start or F9 to begin detection.",
                                      fg=UI_MUTED, bg=UI_SURFACE, anchor="center", justify="center",
                                      wraplength=APP_WIDTH - 90)
        self._detail_label.pack(fill="x", padx=16, pady=(0, 12))
        self._start_button, self._box_toggle_button = build_action_bar(
            bottom, [("Locate (F7)", self._request_autolocate), ("Region (F8)", self._request_selection)],
            (f"Start  ({self.enter_hotkey.upper()})", self._start_or_stop), self._toggle_box_visibility)
        tk.Label(status, text="Auto-locate currently only recognizes the Combat Power reset dialog.",
                 fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 8), anchor="center",
                 justify="center", wraplength=APP_WIDTH - 90).pack(fill="x", padx=16, pady=(0, 12))

        if self._owns_discord:      # standalone only: hosted, audio lives in Settings
            audio = self._card(outer)
            audio.pack(fill="x", pady=(14, 0))
            tk.Label(audio, text="Detection audio", fg=UI_TEXT, bg=UI_SURFACE,
                     font=("Segoe UI", 12, "bold"), anchor="center").pack(fill="x", padx=16, pady=(14, 3))
            tk.Label(audio, text="Record a message or use the built-in beep.", fg=UI_MUTED,
                     bg=UI_SURFACE, anchor="center").pack(fill="x", padx=16, pady=(0, 10))
            audio_buttons = tk.Frame(audio, bg=UI_SURFACE)
            audio_buttons.pack(padx=16, pady=(0, 14))
            self._record_button = self._button(audio_buttons, "Record  (F11)",
                                               lambda: self._request_audio(self.alert.toggle), UI_BUTTON, UI_TEXT)
            self._record_button.pack(side="left")
            self._mute_images = []
            for selected in (False, True):
                image = Image.new("RGB", (168, 84), UI_SURFACE)
                draw = ImageDraw.Draw(image)
                draw.rounded_rectangle((0, 0, 167, 83), radius=42,
                                       fill=UI_PRIMARY if selected else UI_BORDER)
                x = 87 if selected else 6
                draw.ellipse((x, 6, x + 75, 77), fill="white")
                self._mute_images.append(ImageTk.PhotoImage(
                    image.resize((56, 28), Image.Resampling.LANCZOS), master=root))
            self._mute_var = tk.BooleanVar(root, value=False)
            self._mute_button = tk.Checkbutton(
                audio_buttons, text="Mute  (F10)", command=self._toggle_beep, variable=self._mute_var,
                image=self._mute_images[0], selectimage=self._mute_images[1],
                indicatoron=False, compound="left", relief="flat", offrelief="flat",
                borderwidth=0, bg=UI_SURFACE, fg=UI_TEXT, selectcolor=UI_SURFACE,
                activebackground=UI_SURFACE, activeforeground=UI_TEXT,
                highlightbackground=UI_SURFACE, highlightcolor=UI_PRIMARY,
                highlightthickness=1, takefocus=True, padx=6, pady=5, cursor="hand2")
            self._mute_button.pack(side="left", padx=8)
            self._button(audio_buttons, "Reset  (F12)", lambda: self._request_audio(self.alert.reset),
                         UI_BUTTON, UI_TEXT).pack(side="left")

        if self._owns_discord:
            # Standalone only: in the shell the Discord controls sit above the tabs.
            discord = self._card(outer)
            discord.pack(fill="x", pady=(14, 0))
            tk.Label(discord, text="Discord alerts", fg=UI_TEXT, bg=UI_SURFACE,
                     font=("Segoe UI", 12, "bold"), anchor="center").pack(fill="x", padx=16, pady=(14, 3))
            discord_buttons = tk.Frame(discord, bg=UI_SURFACE)
            discord_buttons.pack(padx=16, pady=(0, 14))
            self._discord_var = tk.BooleanVar(root, value=self.discord.enabled)
            self._discord_button = tk.Checkbutton(
                discord_buttons, text="Discord alerts", command=self._toggle_discord, variable=self._discord_var,
                image=self._mute_images[0], selectimage=self._mute_images[1], indicatoron=False,
                compound="left", relief="flat", offrelief="flat", borderwidth=0, bg=UI_SURFACE,
                fg=UI_TEXT, selectcolor=UI_SURFACE, activebackground=UI_SURFACE,
                activeforeground=UI_TEXT, highlightbackground=UI_SURFACE, highlightcolor=UI_PRIMARY,
                highlightthickness=1, takefocus=True, padx=6, pady=5, cursor="hand2",
                state="normal" if self.discord.supported else "disabled")
            self._discord_button.pack(side="left")
            self._discord_settings_button = self._button(
                discord_buttons, "Discord settings",
                self._open_discord_settings,
                UI_BUTTON, UI_TEXT)
            self._discord_settings_button.pack(side="left", padx=(8, 0))
            if not self.discord.supported:
                self._log("Discord alerts need Windows DPAPI and are unavailable here.")
        else:
            self._discord_var = None

        if self._is_placeholder_region:
            self._log("No saved region yet — press 'Choose region' (F8) or 'Auto-locate' (F7) to set one.")
        else:
            self._log("Ready. Select the number region, then start watching.")

        overlay = tk.Toplevel(root)
        overlay.overrideredirect(True)
        overlay.attributes("-topmost", True)
        overlay.attributes("-transparentcolor", "black")
        overlay.configure(bg="black")
        overlay.resizable(False, False)
        canvas = tk.Canvas(overlay, bg="black", highlightthickness=0)
        canvas.pack()
        self._rect_id = canvas.create_rectangle(0, 0, 0, 0, outline=self.COLOR,
                                                 width=self.BORDER * 2, fill="black", tags="border")
        self._wave_ids = [canvas.create_line(0, 0, 0, 0, fill=self.COLOR,
                                             width=self.BORDER * 2, tags="border")
                          for _ in range(64)]
        for corner in ("nw", "ne", "sw", "se"):
            self._handle_ids[corner] = canvas.create_rectangle(0, 0, 0, 0, fill=self.COLOR,
                                                                 outline="", tags=("handle", f"handle_{corner}"))
        canvas.tag_bind("border", "<ButtonPress-1>", self._on_move_press)
        canvas.tag_bind("border", "<B1-Motion>", self._on_move_drag)
        canvas.tag_bind("border", "<ButtonRelease-1>", self._on_release)
        for corner in ("nw", "ne", "sw", "se"):
            canvas.tag_bind(f"handle_{corner}", "<ButtonPress-1>",
                            lambda e, c=corner: self._on_resize_press(e, c))
            canvas.tag_bind(f"handle_{corner}", "<B1-Motion>", self._on_resize_drag)
            canvas.tag_bind(f"handle_{corner}", "<ButtonRelease-1>", self._on_release)
        self.root, self.overlay, self._canvas, self._outer = root, overlay, canvas, outer
        self._sync_geometry()
        if host is None:
            root.update_idletasks()
            width = max(540, root.winfo_reqwidth())
            height = max(610, root.winfo_reqheight())
            root.geometry(f"{width}x{height}")
            root.minsize(width, height)
        return root

    @staticmethod
    def _card(parent):
        return tk.Frame(parent, bg=UI_SURFACE, highlightbackground=UI_BORDER,
                        highlightthickness=1)

    @staticmethod
    def _button(parent, text, command, bg, fg):
        return tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                         activebackground=UI_PRIMARY_ACTIVE, activeforeground=UI_BG,
                         highlightbackground=UI_BORDER, highlightcolor=UI_ACCENT,
                         highlightthickness=1,
                         disabledforeground=UI_MUTED, relief="flat", bd=0, padx=14, pady=10,
                         cursor="hand2", font=("Segoe UI", 10, "bold"), takefocus=True)

    def _log(self, message):
        self._activity_pending.put(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}")

    def _request_selection(self):
        self._selection_requested.set()

    def _request_autolocate(self):
        self._autolocate_requested.set()

    def _toggle_box_visibility(self):
        """Show/hide the on-screen overlay box, purely visual — OCR keeps
        reading self.region either way, since it screenshots the region
        directly and never depends on the overlay window being shown."""
        self._box_visible = not self._box_visible
        if self._box_visible and not self._selecting:
            self.overlay.deiconify()
        else:
            self.overlay.withdraw()
        self._box_toggle_button.config(text="Show box" if not self._box_visible else "Hide box")

    def _request_audio(self, action):
        self._audio_requests.put(action)

    def _start_or_stop(self):
        if not self._ocr_available or self._selecting:
            return
        if self.enter_on or self._start_after is not None:
            self._cancel_start()
            self._set_enter_on(False)
            self.status_text = "paused"
            self._log("Detection paused.")
            return
        self._countdown_start(3)

    def _countdown_start(self, seconds):
        self.status_text = f"Starting in {seconds}… click your game target now."
        self._log(self.status_text)
        self._start_button.config(text=f"Cancel  ({self.enter_hotkey.upper()})")
        self._start_after = self.root.after(1000, self._finish_countdown, seconds - 1)

    def _finish_countdown(self, seconds):
        self._start_after = None
        if seconds:
            self._countdown_start(seconds)
            return
        if self.enter_spam_enabled and self.root.focus_displayof() is not None:
            self.status_text = "Start cancelled. Focus the game, then press F9."
            self._log(self.status_text)
            return
        self.hit = self._prev_hit = False
        self.last_value = None
        self._set_enter_on(True)
        if self.enter_on:
            self.status_text = "watching…"
            self._log("Detection started.")

    def _cancel_start(self):
        if self._start_after is not None:
            self.root.after_cancel(self._start_after)
            self._start_after = None

    def _sync_geometry(self):
        x, y, w, h = self.region
        b, hs = self.BORDER, self.HANDLE_SIZE
        W, H = w + b * 2, h + b * 2
        self.overlay.geometry(f"{W}x{H}+{x - b}+{y - b}")
        self._canvas.config(width=W, height=H)
        self._canvas.coords(self._rect_id, 0, 0, W - 1, H - 1)
        points = ((0, 0), (W - 1, 0), (W - 1, H - 1), (0, H - 1), (0, 0))
        for i, item in enumerate(self._wave_ids):
            side, step = divmod(i, 16)
            x1, y1 = points[side]
            x2, y2 = points[side + 1]
            dx, dy = (x2 - x1) / 16, (y2 - y1) / 16
            self._canvas.coords(item, x1 + step * dx, y1 + step * dy,
                                x1 + (step + 1) * dx, y1 + (step + 1) * dy)
        for corner, (hx, hy) in {"nw": (0, 0), "ne": (W, 0), "sw": (0, H), "se": (W, H)}.items():
            self._canvas.coords(self._handle_ids[corner], hx - hs, hy - hs, hx + hs, hy + hs)

    def _on_move_press(self, event):
        self._drag = {"mode": "move", "sx": event.x_root, "sy": event.y_root,
                       "orig": tuple(self.region)}

    def _on_move_drag(self, event):
        d = self._drag
        if d.get("mode") != "move":
            return
        dx, dy = event.x_root - d["sx"], event.y_root - d["sy"]
        ox, oy, w, h = d["orig"]
        self.region = [ox + dx, oy + dy, w, h]
        b = self.BORDER
        self.overlay.geometry(f"+{self.region[0] - b}+{self.region[1] - b}")

    def _on_resize_press(self, event, corner):
        self._drag = {"mode": "resize", "corner": corner, "sx": event.x_root, "sy": event.y_root,
                       "orig": tuple(self.region)}

    def _on_resize_drag(self, event):
        d = self._drag
        if d.get("mode") != "resize":
            return
        dx, dy = event.x_root - d["sx"], event.y_root - d["sy"]
        ox, oy, ow, oh = d["orig"]
        x1, y1, x2, y2 = ox, oy, ox + ow, oy + oh
        corner = d["corner"]
        if "n" in corner: y1 = min(y1 + dy, y2 - self.MIN_SIZE)
        if "s" in corner: y2 = max(y2 + dy, y1 + self.MIN_SIZE)
        if "w" in corner: x1 = min(x1 + dx, x2 - self.MIN_SIZE)
        if "e" in corner: x2 = max(x2 + dx, x1 + self.MIN_SIZE)
        self.region = [x1, y1, x2 - x1, y2 - y1]
        self._sync_geometry()

    def _on_release(self, _event):
        self._drag = {}
        save_region(tuple(self.region))

    def _start_selection(self):
        self._cancel_start()
        self._region_revision += 1
        self._selecting = True
        self._set_enter_on(False)
        self._unlock_mouse()
        self.hit = self._prev_hit = False
        self.last_value = None
        self.status_text = "Drag to select a region"
        self._drag = {}
        self.overlay.withdraw()
        if self._selector is not None:
            self._selector.reset()
        else:
            self._selector = RegionSelector(parent=self.root, on_done=self._finish_selection)

    def _finish_selection(self, region):
        if region is not None:
            self.region = list(region)
            save_region(region)
            self._is_placeholder_region = False
        self._selector = None
        self._region_revision += 1
        self.hit = self._prev_hit = False
        self.last_value = None
        self.status_text = "paused"
        self._log("Region selected. Press Start or F9 to begin.")
        self._sync_geometry()
        self.root.deiconify()
        if self._box_visible:
            self.overlay.deiconify()
        self._selecting = False

    def _quit(self):
        self.stop()
        self.root.destroy()

    def stop(self):
        """Release everything this mode holds - hotkeys, threads, mouse lock,
        overlay, its widgets - but leave the Tk root alone, so the tabbed
        shell (run_app) can keep the window and start the other mode in it.
        Idempotent: the shell calls it on every tab switch and on close."""
        if not self._running:
            return
        print("\nStopped.")
        self._running = False
        if self._owns_discord:
            self.discord.close()
        target = getattr(self, "_activation_target", None)
        if target is not None and hasattr(target, "close"):
            target.close()
        self._unlock_mouse()
        if self._owns_discord:
            self._audio.close()
        hotkeys = ["f7", "f8", "f11", "f12", self.beep_hotkey, self.enter_hotkey]
        for hk in hotkeys:
            try:
                keyboard.remove_hotkey(hk)
            except (KeyError, ValueError):
                pass
        self._cancel_start()
        if self.overlay is not None:
            self.overlay.destroy()
            self.overlay = None
        outer = getattr(self, "_outer", None)
        if outer is not None and outer.winfo_exists():
            outer.destroy()

    def _lock_mouse(self):
        """Pin the cursor to its current on-screen position (Windows only) so
        it can't drift off the click target while spam is running. Windows
        silently clears ClipCursor on focus changes — which happens
        constantly here since the game, not this overlay, is the foreground
        window while playing — so the spam loop calls _reassert_mouse_lock()
        on a short timer to keep re-applying the same rect."""
        if platform.system() != "Windows":
            return
        try:
            import ctypes
            from ctypes import wintypes
            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            self._lock_rect = wintypes.RECT(pt.x, pt.y, pt.x + 1, pt.y + 1)
            ctypes.windll.user32.ClipCursor(ctypes.byref(self._lock_rect))
        except Exception as e:
            print(f"  [warning] Could not lock mouse position: {e}", flush=True)

    def _reassert_mouse_lock(self):
        """Re-apply the already-captured clip rect (does NOT re-read the
        current cursor position, so a reset-then-drift window can't shift
        the locked point)."""
        if platform.system() != "Windows" or self._lock_rect is None:
            return
        try:
            import ctypes
            ctypes.windll.user32.ClipCursor(ctypes.byref(self._lock_rect))
        except Exception:
            pass

    def _unlock_mouse(self):
        if platform.system() != "Windows":
            return
        try:
            import ctypes
            ctypes.windll.user32.ClipCursor(None)
        except Exception:
            pass
        self._lock_rect = None

    def _set_enter_on(self, value: bool):
        """Single place that flips enter_on so the mouse lock always tracks
        it, no matter which of the several call sites (hotkey, auto-stop on
        detection, false-positive resume) changes the state."""
        if value and (self._selecting or not self._ocr_available):
            return
        if value and self._is_placeholder_region:
            self.status_text = "No region set — press 'Choose region' (F8) or 'Auto-locate' (F7) first."
            self._log(self.status_text)
            return
        if (value and self.enter_spam_enabled and self.root is not None
                and self.root.focus_displayof() is not None):
            self.status_text = "Focus the game, then press F9."
            self._log(self.status_text)
            return
        if value == self.enter_on:
            return
        self.enter_on = value
        self._activation += 1
        if value:
            self.resets = 0                       # resets seen this activation
            previous = getattr(self, "_activation_target", None)
            if previous is not None and hasattr(previous, "close"):
                previous.close()
            self._activation_target = None
            own_hwnds = []
            for window in (self.root, self.overlay):
                try:
                    own_hwnds.append(window.winfo_id())
                except (AttributeError, tk.TclError):
                    pass
            self._activation_target = bind_foreground_target(
                self.region, own_hwnds, report=self._log if self._discord_on() else None)
            if self._discord_on() and self._activation_target is None:
                self._log("Discord images unavailable for this activation; text alerts still work.")
        if value and self.enter_spam_enabled:
            self._lock_mouse()
        else:
            self._unlock_mouse()

    def _toggle_enter_spam(self):
        """Toggle OCR and automation. Start each activation with a fresh read."""
        if not self._ocr_available or self._selecting:
            return
        if self._start_after is not None:
            self._cancel_start()
            self.status_text = "paused"
            return
        self.hit = False
        self._prev_hit = False
        self.last_value = None
        requested = not self.enter_on
        self._set_enter_on(requested)
        if self.enter_on == requested:
            self.status_text = "watching…" if self.enter_on else "paused"
        self._log(f"F9: {'started' if self.enter_on else 'paused'}.")

    def _toggle_beep(self):
        """Hotkey callback — mutes/unmutes the detection audio (shared with
        Cubes), independent of the Enter+Click spam state."""
        self._audio.set_muted(not self._audio.muted)
        self.beep_enabled = not self._audio.muted

    def _discord_on(self):
        return self.discord.enabled and self._discord_allowed()

    def _open_discord_settings(self):
        """Standalone Flames: the shared dialog, parented to our own root."""
        def cleared():
            if self._discord_var is not None:
                self._discord_var.set(False)
        open_discord_settings(self.root, self.discord, self._log, on_change=cleared)

    def _toggle_discord(self):
        requested = not self.discord.enabled
        try:
            if not self.discord.set_enabled(requested):
                self._log("Set Discord webhook and user ID before enabling alerts.")
                return
        except OSError:
            self._log("Could not save Discord settings.")
        else:
            self._log(f"Discord alerts {'enabled' if requested else 'disabled'}.")
        finally:
            if self._discord_var is not None:
                self._discord_var.set(self.discord.enabled)

    def _play_alert(self):
        self._audio.play()

    @staticmethod
    def _jittered(interval, spread=SPAM_JITTER):
        """Randomize *interval* by +/- spread so spammed presses/clicks don't
        land on a perfectly even, obviously-scripted cadence."""
        return interval * random.uniform(1 - spread, 1 + spread)

    def _spam_loop(self):
        """Input thread. Flames now presses the way Cubes does: one reset is one
        fixed sequence - left click, then Enters, ~90 ms apart - and nothing
        else is pressed until the box has changed (the dialog redrew), held
        still, and the OCR thread has read that settled frame. No continuous
        cadence, so a press can never land on top of a fresh popup.
        pydirectinput is used because the game reads DirectInput state, which
        pyautogui/keyboard SendInput can be invisible to."""
        def active():
            return self._running and self.enter_on and not self.hit and not self._selecting

        with mss.MSS() as sct:
            while self._running:
                if not active():
                    time.sleep(0.005)
                    continue
                self._reassert_mouse_lock()
                before = np.asarray(_grab(tuple(self.region), sct).convert("L"), dtype=np.int16)
                pydirectinput.click()
                for _ in range(CUBES_SEQUENCE_ENTERS):
                    time.sleep(self._jittered(CUBES_PRESS_GAP))
                    if not active():
                        break
                    pydirectinput.press("enter")
                    self._reassert_mouse_lock()
                # Wait for the box to change, then to hold still (two polls agree).
                deadline = time.perf_counter() + FLAMES_CHANGE_TIMEOUT
                prev, changed = before, False
                while active() and time.perf_counter() < deadline:
                    time.sleep(CUBES_CHANGE_POLL)
                    self._reassert_mouse_lock()
                    cur = np.asarray(_grab(tuple(self.region), sct).convert("L"), dtype=np.int16)
                    if cur.shape != prev.shape:
                        break
                    diff = (np.abs(cur - prev) > 40).mean()
                    if not changed:
                        changed = diff >= CUBES_CHANGE_FRAC
                    elif diff < CUBES_CHANGE_FRAC:
                        break                           # changed and now still
                    prev = cur
                # Count resets by what happened on screen, not by sequences sent: when the
                # game is still animating, a sequence lands on nothing and the next one
                # does the work - counting sends reported about double the real number.
                if changed:
                    self.resets += 1
                # Let the OCR thread finish one read of the settled frame before pressing again.
                reads, deadline = self._reads, time.perf_counter() + FLAMES_READ_WAIT
                while active() and self._reads == reads and time.perf_counter() < deadline:
                    time.sleep(0.005)
                    self._reassert_mouse_lock()

    def _read_with_retry(self, sct):
        try:
            return read_delta(tuple(self.region), sct=sct)
        except Exception as e:
            self._set_enter_on(False)
            self.status_text = "OCR error - see activity"
            self._log(f"OCR stopped: {e}")
            return None, None

    def _ocr_loop(self):
        """
        Runs on its own thread, back-to-back with no artificial delay (unless
        min_read_gap > 0) — decoupled from tkinter's event loop entirely, so
        the UI never blocks on a screenshot+OCR call and the next read starts
        the instant the previous one finishes. Only touches plain attributes
        (never the canvas directly — Tk calls must stay on the main thread);
        _render() picks those up on its own tick.
        """
        with mss.MSS() as sct:
            while self._running:
                if self._selecting or not self.enter_on or not self._ocr_available:
                    time.sleep(RENDER_INTERVAL)
                    continue
                revision = self._region_revision
                activation = self._activation
                t0 = time.perf_counter()
                value, _raw_img = self._read_with_retry(sct)
                self._reads += 1
                if (self._selecting or revision != self._region_revision
                        or not self.enter_on or activation != self._activation):
                    continue

                if value and not self._prev_hit:
                    # New detection (edge-triggered, so a popup that stays on
                    # screen for several reads doesn't re-trigger this every
                    # frame). Stop the spam immediately so it doesn't click
                    # through the popup, then take independent follow-up
                    # reads before believing it — a single stray OCR frame
                    # was producing occasional false positives, so requiring
                    # a confirming read earns the beep. Retries up to
                    # CONFIRM_ATTEMPTS times rather than requiring only the
                    # very next read to also succeed: spam is already
                    # stopped at this point (self.hit is True), so retrying
                    # costs nothing but a little time, whereas requiring
                    # exactly one immediate follow-up was discarding real
                    # detections — and resuming spam through the still-
                    # visible popup — whenever OCR missed just that one
                    # retry (e.g. a fade-in animation frame).
                    self.hit = True
                    self._unlock_mouse()
                    self.status_text = "confirming…"

                    confirm = None
                    confirm_img = None
                    aborted = False
                    for _ in range(CONFIRM_ATTEMPTS):
                        confirm, confirm_img = self._read_with_retry(sct)
                        if (self._selecting or revision != self._region_revision
                                or not self.enter_on or activation != self._activation):
                            aborted = True
                            break
                        if confirm:
                            break
                    if aborted:
                        continue
                    if confirm:
                        value = f"{confirm} after {self.resets} reset(s)"
                        self.status_text = value
                        self.last_value = confirm
                        self._log(f"Detected {value}.")
                        target = self._activation_target
                        self._set_enter_on(False)
                        try:
                            save_success_capture(confirm_img, confirm)
                        except Exception:
                            pass
                        if self._discord_on():
                            if target is not None and not target_is_current(target):
                                target = None
                            if not self.discord.schedule(value, target, activation=activation):
                                self._log("Discord alert skipped.")
                        if self.beep_enabled:
                            now = time.perf_counter()
                            if now - self.last_beep_time >= BEEP_COOLDOWN:
                                threading.Thread(target=self._play_alert, daemon=True).start()
                                self.last_beep_time = now
                        self._log("Detection paused after confirmed value.")
                    else:
                        self._log(f"Ignored a {CONFIRM_ATTEMPTS}-frame OCR false positive.")
                        value = None
                        self.hit = False
                        self.status_text = "watching…"
                        self.last_value = None
                        if self.enter_spam_enabled:
                            self._lock_mouse()
                elif value:
                    self.hit = True
                    self.status_text = value
                    self.last_value = value
                else:
                    self.hit = False
                    self.status_text = "watching…"
                    self.last_value = None

                self._prev_hit = self.hit

                if self.min_read_gap > 0:
                    remaining = self.min_read_gap - (time.perf_counter() - t0)
                    if remaining > 0:
                        time.sleep(remaining)

    @staticmethod
    def _wave_color(phase, detected=False):
        """Blend red shades after detection; use the control colors otherwise."""
        palette = (("#FF3030", "#FF9090", "#A81818", "#FF3030") if detected else
                   (UI_PRIMARY, UI_ACCENT, UI_BUTTON, UI_PRIMARY))
        position = (phase % 1) * 3
        index = int(position)
        blend = position - index
        start, end = palette[index:index + 2]
        rgb = [round(int(start[i:i + 2], 16) * (1 - blend)
                     + int(end[i:i + 2], 16) * blend) for i in (1, 3, 5)]
        return "#" + "".join(f"{channel:02x}" for channel in rgb)

    def _render(self):
        """Fast, OCR-free UI repaint tick — just reflects whatever state the
        background OCR loop (or the spam loop) last wrote."""
        if not self._running:
            return                      # stop() ran; widgets are gone, don't reschedule
        while not self._toggle_requests.empty():
            self._toggle_requests.get_nowait()
            self._toggle_enter_spam()
        if self._selection_requested.is_set():
            self._selection_requested.clear()
            self._start_selection()
        if self._autolocate_requested.is_set():
            self._autolocate_requested.clear()
            self._auto_locate()
        # Keep microphone operations outside the Windows keyboard hook.
        try:
            action = self._audio_requests.get_nowait()
        except queue.Empty:
            pass
        else:
            action()
            self._log(self.alert.status)
        color = self.COLOR_HIT if self.hit else self.COLOR
        if self._canvas:
            detected = self.hit
            if not detected:
                self._wave_phase = time.monotonic() / 8
            phase = self._wave_phase
            self._canvas.itemconfig(self._rect_id, outline=self._wave_color(phase, detected))
            for i, item in enumerate(self._wave_ids):
                self._canvas.itemconfig(item, fill=self._wave_color(phase - i / 64, detected))
            for corner, offset in {"nw": 0, "ne": 0.25, "se": 0.5, "sw": 0.75}.items():
                self._canvas.itemconfig(self._handle_ids[corner],
                                        fill=self._wave_color(phase - offset + 0.5, detected))
        if self._status_label:
            active = self.enter_on and not self.hit
            heading = "WATCHING" if active else ("DETECTED" if self.hit else "PAUSED")
            self._status_label.config(text=heading, fg=color if active or self.hit else UI_MUTED)
            if self.status_text != "paused":
                detail = self.status_text
            elif self._activity_lines:
                detail = self._activity_lines[-1][21:]      # latest log line, minus its timestamp
            else:
                detail = "Press Start or F9 to watch the selected region."
            if self.enter_spam_enabled and active:
                detail += "  Enter and click automation is active."
            self._detail_label.config(text=detail)
            button_text = ("Cancel" if self._start_after is not None else
                           "Stop" if self.enter_on else "Start")
            self._start_button.config(text=f"{button_text}  ({self.enter_hotkey.upper()})",
                                      state="normal" if self._ocr_available and not self._selecting else "disabled")
            self.beep_enabled = not self._audio.muted
            if self._mute_button is not None:
                if self.beep_enabled:
                    self._mute_button.deselect()
                else:
                    self._mute_button.select()
            if self._discord_button is not None:
                if self.discord.enabled:
                    self._discord_button.select()
                else:
                    self._discord_button.deselect()
            if self._record_button is not None:
                self._record_button.config(text=("Save message" if self.alert.recording else "Record") + "  (F11)")
        activity_changed = False
        for _ in range(100):
            try:
                line = self._activity_pending.get_nowait()
            except queue.Empty:
                break
            self._activity_lines.append(line)
            self._mirror(line)
            activity_changed = True
        self._activity_lines = self._activity_lines[-40:]
        if self._activity_list and activity_changed:
            self._activity_list.config(state="normal")
            self._activity_list.delete("1.0", tk.END)
            for line in self._activity_lines:
                self._activity_list.insert(tk.END, line + "\n")
            self._activity_list.config(state="disabled")
            self._activity_list.yview_moveto(1)
        self.root.after(int(RENDER_INTERVAL * 1000), self._render)

    def _check_tesseract(self):
        """Spawns `tesseract --version` (25-120 ms) - off the UI thread, so a
        tab switch into Flames doesn't stall on it. _ocr_available starts
        True and only ever flips to False here, and _log is queue-based, so
        nothing about this needs the main thread."""
        def probe():
            try:
                # Not pytesseract.get_tesseract_version(): it spawns without the
                # hide flag, which pops a console window from a windowed exe.
                import subprocess
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                subprocess.run([pytesseract.pytesseract.tesseract_cmd, "--version"], check=True,
                               capture_output=True, startupinfo=si,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as error:
                self._ocr_available = False
                self.status_text = "Tesseract is unavailable - see activity"
                self._log(f"Tesseract unavailable: {error}")
            else:
                self._log("Tesseract ready.")
        threading.Thread(target=probe, daemon=True, name="tesseract-probe").start()

    def _check_autolocate(self):
        try:
            self._label_template_gray = np.array(Image.open(LABEL_TEMPLATE_PATH).convert("L"))
        except Exception as error:
            self._autolocate_available = False
            self._log(f"Auto-locate unavailable: {error}")
            return
        self._log("Auto-locate ready (currently recognizes only the Combat Power reset dialog).")
        # Warm cv2 off the main thread — see _load_cv2. Must NOT run inline here:
        # this is called during startup, and doing the 1.3 s import on the main
        # thread would just move the delay to before the window instead of
        # removing it. A failure only surfaces on F7, where _auto_locate reports it.
        threading.Thread(target=_load_cv2, daemon=True, name="cv2-warmup").start()

    def _auto_locate(self):
        """F7: screenshot the whole desktop, find the 'Combat Power Change'
        label via multi-scale template matching, snap the box onto the AFTER
        number field(s), and move the real cursor onto the matching Reset
        button. Every panel shows this label — BEFORE and however many AFTER
        panels there are (1 for Reset x1, 3 for Reset x3) — and they always
        lay out left-to-right with BEFORE first, so the leftmost match is
        dropped and one box is sized to cover the rest: just the single
        number on x1, or all of them at once on x3. The detected panel count
        also picks which Reset button (x1 or x3) the cursor goes to — the
        button row is centered under the whole dialog rather than fixed
        relative to BEFORE, so its offset genuinely differs between the two
        dialog widths."""
        if not self._autolocate_available or self._selecting:
            return
        self._cancel_start()
        self._set_enter_on(False)
        self._unlock_mouse()
        self._log("Auto-locate: scanning the screen...")
        if self._detail_label is not None:      # the scan blocks the UI thread for seconds
            self._detail_label.config(text="Auto-locate: scanning the screen...")
            self._detail_label.update_idletasks()

        with mss.MSS() as sct:
            desktop, in_game = search_area(sct)      # only the game window: a stream shows the same dialog
            shot = sct.grab(desktop)
        if not in_game:
            self._log("Auto-locate: MapleStory window not found - searching the whole screen.")
        full_gray = np.array(Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX").convert("L"))
        try:
            # Every distinct match at the best scale, not just the global best, so
            # the BEFORE panel's near-identical label isn't missed for scoring a
            # hair under the AFTER one.
            best_val, peaks, best_shape = locate_label(full_gray, self._label_template_gray)
        except Exception as error:
            self._log(f"Auto-locate unavailable: {error}")
            return
        if not peaks:
            self._log(f"Auto-locate: panel not found (best match {best_val:.2f}).")
            return
        sh, sw = best_shape

        # Panels always lay out left-to-right with BEFORE first, whether it's
        # a Reset x1 (BEFORE + 1 AFTER = 2 matches) or Reset x3 (BEFORE + 3
        # AFTER = 4 matches) dialog, so the leftmost match is always BEFORE
        # and everything else is an AFTER panel that actually carries a
        # value. One box is sized to cover just the single AFTER number on
        # x1, or all of them at once (one wide box) on x3.
        peaks_sorted = sorted(peaks, key=lambda p: p[0])
        before_x, before_y = peaks_sorted[0]
        after_peaks = peaks_sorted[1:]
        if not after_peaks:
            self._log("Auto-locate: only found the BEFORE panel — AFTER panel(s) not detected.")
            return

        number_rects = []
        for (px, py) in after_peaks:
            number_rects.append(cp_number_box(px + desktop["left"], py + desktop["top"], sw, sh))

        left = min(r[0] for r in number_rects)
        top = min(r[1] for r in number_rects)
        right = max(r[0] + r[2] for r in number_rects)
        bottom = max(r[1] + r[3] for r in number_rects)

        self.region = [left, top, right - left, bottom - top]
        save_region(tuple(self.region))
        self._is_placeholder_region = False
        self._region_revision += 1
        self.hit = self._prev_hit = False
        self.last_value = None
        self.status_text = "paused"
        self._sync_geometry()
        self._log(f"Auto-locate: found {len(after_peaks)} AFTER panel(s) "
                  f"({best_val:.2f} confidence), moved box to {tuple(self.region)}.")

        if len(after_peaks) == 1:
            dx_ratio, dy_ratio = LABEL_TO_RESET_X1_DX_RATIO, LABEL_TO_RESET_X1_DY_RATIO
            w_ratio, h_ratio = RESET_X1_WIDTH_RATIO, RESET_X1_HEIGHT_RATIO
            button_name = "Reset x1"
        else:
            dx_ratio, dy_ratio = LABEL_TO_RESET_X3_DX_RATIO, LABEL_TO_RESET_X3_DY_RATIO
            w_ratio, h_ratio = RESET_X3_WIDTH_RATIO, RESET_X3_HEIGHT_RATIO
            button_name = "Reset x3"

        lx = before_x + desktop["left"]
        ly = before_y + desktop["top"]
        rx = round(lx + dx_ratio * sw)
        ry = round(ly + dy_ratio * sh)
        rw = round(sw * w_ratio)
        rh = round(sh * h_ratio)
        self._log(f"Auto-locate: moving cursor to {button_name}.")
        threading.Thread(target=smooth_move_to,
                          args=(rx + rw // 2, ry + rh // 2), daemon=True).start()

    def run(self, host=None):
        root = self._build_window(host)
        self._check_tesseract()
        self._check_autolocate()

        def register_hotkeys():
            # keyboard.add_hotkey re-installs its global Windows hook on the first
            # call after a remove - measured up to 225 ms - which is why this runs
            # on a worker thread: every callback here only pushes onto a queue or
            # flips a flag (never touches Tk), so nothing about it needs the UI
            # thread, and a tab switch into Flames stays instant.
            keyboard.add_hotkey("f8", self._selection_requested.set,
                                suppress=True, trigger_on_release=True)
            keyboard.add_hotkey("f7", self._autolocate_requested.set,
                                suppress=True, trigger_on_release=True)
            keyboard.add_hotkey("f11", self._audio_requests.put, args=(self.alert.toggle,),
                                suppress=True, trigger_on_release=True)
            keyboard.add_hotkey("f12", self._audio_requests.put, args=(self.alert.reset,),
                                suppress=True, trigger_on_release=True)
            keyboard.add_hotkey(self.beep_hotkey, self._toggle_beep)
            keyboard.add_hotkey(self.enter_hotkey, self._toggle_requests.put, args=(True,),
                                suppress=True, trigger_on_release=True)
        threading.Thread(target=register_hotkeys, daemon=True, name="hotkeys").start()
        print("[hotkey] F8: draw a new region; Escape: cancel selection.", flush=True)
        print("[hotkey] F7: auto-locate the Combat Power Change panel and move the box + cursor there.", flush=True)
        print("[hotkey] F11: start recording; F11 again: save message. "
              "Repeat to replace it. See [audio] messages for recording status.", flush=True)
        print("[hotkey] F12: delete message and restore beep (mute unchanged).", flush=True)
        print(f"[hotkey] {self.beep_hotkey.upper()}: mute/unmute detection audio.", flush=True)
        if self.enter_spam_enabled:
            print(f"[hotkey] Press {self.enter_hotkey.upper()} to start/stop Enter+Left-Click spam "
                  f"(starts OFF — click + {CUBES_SEQUENCE_ENTERS} Enters {CUBES_PRESS_GAP*1000:.0f}ms apart, "
                  f"then wait for the dialog to redraw and be read, repeat; "
                  f"stops automatically — with one beep — the instant a '+<number>' is detected).\n",
                  flush=True)
            self._spam_thread = threading.Thread(target=self._spam_loop, daemon=True)
            self._spam_thread.start()
        self._ocr_thread = threading.Thread(target=self._ocr_loop, daemon=True)
        self._ocr_thread.start()
        root.after(int(RENDER_INTERVAL * 1000), self._render)
        if host is not None:
            return                      # the shell owns the mainloop
        try:
            root.mainloop()
        except KeyboardInterrupt:
            self._quit()

# ── Visual region selector (initial placement) ──────────────────────────────

BORDER_COLOR = UI_ACCENT


class RegionSelector:
    MIN_SIZE = 20

    def __init__(self, parent=None, on_done=None):
        self.result = None
        self.on_done = on_done
        self.root = tk.Toplevel(parent) if parent else tk.Tk()
        self.root.title("Select Region")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)

        with mss.MSS() as sct:
            desktop = sct.monitors[0]
        self.left, self.top = desktop["left"], desktop["top"]
        sw, sh = desktop["width"], desktop["height"]
        self.root.geometry(f"{sw}x{sh}+{self.left}+{self.top}")
        # Alpha keeps the desktop visible without making the canvas click-through.
        self.root.attributes("-alpha", 0.3)
        self.root.configure(bg="black")

        self.canvas = tk.Canvas(self.root, bg="black",
                                 highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)

        self._info_font = tkfont.Font(root=self.root, family="Courier", size=11, weight="bold")
        self._bind_events()
        if parent is None:
            self.root.bind("<KeyRelease-F8>", lambda e: self.reset())
        self.reset()

    def reset(self):
        self.rx1 = self.ry1 = self.rx2 = self.ry2 = 0
        self._drag_data = {}
        self.canvas.delete("all")
        self.canvas.create_text(24, 24, anchor="nw", fill="white", font=self._info_font,
                                text="Drag to select | F8: restart | Esc: cancel")
        self.root.lift()
        self.root.focus_force()

    def _draw(self):
        c = self.canvas
        x1, y1, x2, y2 = self.rx1, self.ry1, self.rx2, self.ry2
        c.delete("all")
        c.create_rectangle(x1, y1, x2, y2, outline=BORDER_COLOR, width=2)
        w, h = x2 - x1, y2 - y1
        label = f"  {w}x{h}px  |  Release to select  |  F8=Restart  Esc=Cancel  "
        lx = x1 + w // 2
        ly = y1 - 18 if y1 > 30 else y2 + 18
        c.create_text(lx + 1, ly + 1, text=label, font=self._info_font, fill="black", anchor="center")
        c.create_text(lx,     ly,     text=label, font=self._info_font, fill=BORDER_COLOR, anchor="center")

    def _bind_events(self):
        self.canvas.bind("<ButtonPress-1>",   self._on_press)
        self.canvas.bind("<B1-Motion>",       self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.root.bind("<Escape>",   lambda e: self._quit())

    def _on_press(self, event):
        ex, ey = event.x, event.y
        self._drag_data = {"sx": ex, "sy": ey}
        self.rx1 = self.rx2 = ex
        self.ry1 = self.ry2 = ey

    def _on_drag(self, event):
        ex, ey = event.x, event.y
        d = self._drag_data
        if not d:
            return
        ex = max(0, min(ex, self.canvas.winfo_width()))
        ey = max(0, min(ey, self.canvas.winfo_height()))
        self.rx1, self.rx2 = sorted((d["sx"], ex))
        self.ry1, self.ry2 = sorted((d["sy"], ey))
        self._draw()

    def _on_release(self, event):
        if not self._drag_data:
            return
        self._on_drag(event)
        self._drag_data = {}
        self._confirm()

    def _confirm(self):
        x1, y1 = min(self.rx1, self.rx2), min(self.ry1, self.ry2)
        x2, y2 = max(self.rx1, self.rx2), max(self.ry1, self.ry2)
        if x2 - x1 < self.MIN_SIZE or y2 - y1 < self.MIN_SIZE:
            self.reset()
            return
        self.result = (x1 + self.left, y1 + self.top, x2 - x1, y2 - y1)
        self.root.destroy()
        if self.on_done:
            self.on_done(self.result)

    def _quit(self):
        self.root.destroy()
        if self.on_done:
            self.on_done(None)

    def run(self) -> tuple:
        self.root.mainloop()
        return self.result

# ── Entry point ──────────────────────────────────────────────────────────────

def _open_selector() -> tuple:
    print("  • Click-drag to select a region; release to confirm")
    print("  • Press F8 to clear the selection and draw again")
    print("  • Resize the green box afterward with its corner handles")
    print("  • Press Escape to quit")
    print()
    sel = RegionSelector()
    region = sel.run()
    if region is None:
        print("No region selected.")
        sys.exit(0)
    save_region(region)
    print(f"  Region saved: {region}")
    return region



MODE_FILE = _BASE_DIR / "last_mode.json"


class SharedAudio:
    """The detection sound for the whole app: the recorded message (or the
    built-in beep as fallback) and a mute flag, shared by Flames and Cubes
    and controlled from Settings. Mute persists in MODE_FILE."""
    def __init__(self, log=None):
        self.alert = RecordedAlert(_BASE_DIR / "detection_message.wav")
        self.log = log or (lambda m: None)
        try:
            data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        self.muted = bool(data.get("muted", False))
        self.volume = min(100, max(0, int(data.get("volume", 100))))

    def play(self):
        if not self.muted:
            threading.Thread(target=self._play, daemon=True).start()

    def _play(self):
        """Play the recorded message, or a synthesized beep, at self.volume.
        winsound has no volume control, so the samples are scaled and played
        from memory (synchronously, on this worker thread)."""
        if platform.system() != "Windows" or self.alert.recording:
            beep()
            return
        try:
            import winsound, io
            path = self.alert.path
            if path.exists():
                with wave.open(str(path), "rb") as w:
                    params, frames = w.getparams(), w.readframes(w.getnframes())
                if params.sampwidth == 1:
                    pcm = (np.frombuffer(frames, np.uint8).astype(np.float32) - 128) * (self.volume / 100) + 128
                    frames = np.clip(pcm, 0, 255).astype(np.uint8).tobytes()
                elif params.sampwidth == 2:
                    frames = (np.frombuffer(frames, np.int16).astype(np.float32) * (self.volume / 100)).astype(np.int16).tobytes()
            else:
                rate, params = 22050, (1, 2, 22050, 0, "NONE", "not compressed")
                t = np.arange(int(rate * 0.3)) / rate
                frames = (np.sin(2 * np.pi * 1000 * t) * 12000 * (self.volume / 100)).astype(np.int16).tobytes()
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setparams(params)
                w.writeframes(frames)
            winsound.PlaySound(buf.getvalue(), winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        except Exception as error:
            print(f"[audio] Playback failed: {error}. Using beep.", flush=True)
            beep()

    def set_volume(self, volume):
        self.volume = min(100, max(0, int(float(volume))))
        try:
            data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        data["volume"] = self.volume
        try:
            MODE_FILE.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            pass

    def set_muted(self, muted):
        self.muted = bool(muted)
        try:
            data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        data["muted"] = self.muted
        try:
            MODE_FILE.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            pass
        self.log(f"Audio {'muted' if self.muted else 'unmuted'}.")

    def close(self):
        self.alert.close()


def load_discord_modes():
    """Which tabs may post Discord alerts: {'flames': bool, 'cubes': bool}.
    Lives in MODE_FILE next to the last-tab choice; the webhook itself
    stays in the DPAPI-protected DiscordSettingsStore."""
    try:
        data = json.loads(MODE_FILE.read_text(encoding="utf-8")).get("discord", {})
        return {"flames": bool(data.get("flames", True)), "cubes": bool(data.get("cubes", True))}
    except Exception:
        return {"flames": True, "cubes": True}


def save_discord_modes(modes):
    try:
        data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data["discord"] = {"flames": bool(modes.get("flames")), "cubes": bool(modes.get("cubes"))}
    try:
        MODE_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def load_mode():
    try:
        mode = json.loads(MODE_FILE.read_text(encoding="utf-8")).get("mode")
        return mode if mode in ("flames", "cubes") else None
    except Exception:
        return None


def load_window_pos():
    """Where the window was when it was last closed, or None."""
    try:
        pos = json.loads(MODE_FILE.read_text(encoding="utf-8")).get("window_pos")
        return int(pos[0]), int(pos[1])
    except Exception:
        return None


def save_window_pos(x, y):
    try:
        data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data["window_pos"] = [int(x), int(y)]
    try:
        MODE_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def save_mode(mode):
    try:
        data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data["mode"] = mode
    try:
        MODE_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def run_flames(args, host=None, discord=None, discord_modes=None, audio=None, mirror=None):
        if args.region:
            region = tuple(args.region)
            save_region(region)
        else:
            region = load_region()

        # --reselect is an explicit ask, and --once has no GUI to fall back on, so
        # both still get the blocking full-screen selector. A first launch with
        # nothing saved yet does NOT — that used to drop straight into a
        # full-screen click-drag prompt before the control window ever appeared,
        # which read as the app randomly launching a screenshot tool. It now
        # starts with a harmless placeholder box instead, so the window opens
        # immediately and region selection stays an in-app action (F8/F7).
        if args.reselect or (region is None and args.once):
            print("  Opening region selector...")
            print()
            region = _open_selector()
        elif region is not None:
            print(f"  Last region: left={region[0]}  top={region[1]}  width={region[2]}  height={region[3]}")

        if args.once:
            value, _img = read_delta(region)
            print(f"detected: {value}" if value else "no '+<number>' found")
            sys.exit(0 if value else 1)

        is_placeholder = region is None
        if is_placeholder:
            region = default_region()
            print(f"  No saved region yet — starting with a placeholder box at {region}. "
                  "Use 'Choose region' (F8) or 'Auto-locate' (F7) in the app to set the real one.")

        print(f"\n  Watching region={region} — drag the box to reposition, drag a corner to resize.")
        print("  Close the control window to quit.\n")
        app = OverlayApp(region, is_placeholder_region=is_placeholder, enter_spam=not args.no_enter_spam,
                         discord=discord, discord_allowed=(lambda: discord_modes()["flames"]) if discord_modes else None,
                         audio=audio, mirror=mirror,
                         enter_hotkey=args.enter_hotkey,
                         enter_interval=args.enter_interval,
                         click_interval=args.click_interval,
                         beep_hotkey=args.beep_hotkey,
                         min_read_gap=args.interval)
        if not args.no_capture_check:
            # The exe has no console (console=False in the spec), so the printed summary
            # is invisible there — surface it in the app's own activity log instead.
            start_capture_check(on_done=lambda summary: app._log(format_check_summary(summary).strip()))
        app.run(host)
        return app


class MouseLock:
    """ClipCursor pin, same technique as OverlayApp._lock_mouse: Windows drops
    the clip on every focus change, so the loop re-applies it on a timer."""
    def __init__(self):
        self._rect = None

    def lock(self):
        if platform.system() != "Windows":
            return
        try:
            import ctypes
            from ctypes import wintypes
            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            self._rect = wintypes.RECT(pt.x, pt.y, pt.x + 1, pt.y + 1)
            ctypes.windll.user32.ClipCursor(ctypes.byref(self._rect))
        except Exception:
            pass

    def reassert(self):
        if self._rect is None:
            return
        try:
            import ctypes
            ctypes.windll.user32.ClipCursor(ctypes.byref(self._rect))
        except Exception:
            pass

    def unlock(self):
        if platform.system() != "Windows":
            return
        try:
            import ctypes
            ctypes.windll.user32.ClipCursor(None)
        except Exception:
            pass
        self._rect = None


def mix_colour(a, b, t):
    """Blend two '#RRGGBB' colours: t=0 -> a, t=1 -> b."""
    ca, cb = [int(a[i:i + 2], 16) for i in (1, 3, 5)], [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ca, cb))


class CubeToggle(tk.Canvas):
    """A slide switch for the cube type, after the uiverse 'holo toggle': a
    pill track with the cube pictures at both ends, a glowing thumb that
    slides to the chosen side, and the track/thumb glow in that cube's
    colour (cyan for Glowing, magenta for Bright)."""
    W, H, PAD = 150, 44, 4
    COLOURS = {"glowing": "#50C4D9", "bright": "#C43FCB"}

    def __init__(self, master, variable, keys=("glowing", "bright")):
        super().__init__(master, width=self.W + 2 * 46, height=self.H, bg=UI_SURFACE, highlightthickness=0,
                         cursor="hand2")
        self.var, self.keys = variable, keys
        self._icons = {}
        for key in keys:
            with Image.open(Path(__file__).parent / "assets" / f"cube_{key}.png") as im:
                im = im.convert("RGBA").resize((40, 38), Image.Resampling.NEAREST)
                dim = im.copy()
                dim.putalpha(dim.getchannel("A").point(lambda a: a * 0.35))
                bg = Image.new("RGBA", im.size, UI_SURFACE)
                self._icons[key] = (ImageTk.PhotoImage(Image.alpha_composite(bg, im), master=master),
                                    ImageTk.PhotoImage(Image.alpha_composite(bg, dim), master=master))
        x0 = 46
        self._x0 = x0
        self._track = self.create_rounded(x0, self.PAD, x0 + self.W, self.H - self.PAD, 18, fill=UI_BG, outline=UI_BORDER)
        self._glow = [self.create_oval(0, 0, 0, 0, fill="", outline="", width=0) for _ in range(3)]
        self._thumb = self.create_oval(0, 0, 0, 0, fill=UI_TEXT, outline="")
        self._core = self.create_oval(0, 0, 0, 0, fill=UI_BG, outline="")
        self._label = self.create_text(0, self.H / 2, text="", fill=UI_TEXT, font=("Segoe UI", 9, "bold"))
        self._pics = [self.create_image(23, self.H / 2, image=self._icons[keys[0]][0]),
                      self.create_image(x0 + self.W + 23, self.H / 2, image=self._icons[keys[1]][0])]
        self._pos = 1.0 if variable.get() == keys[1] else 0.0
        self._draw()
        self.bind("<Button-1>", lambda e: variable.set(keys[1] if variable.get() == keys[0] else keys[0]))
        variable.trace_add("write", lambda *_: self._animate())

    def create_rounded(self, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
               x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.create_polygon(pts, smooth=True, **kw)

    def _draw(self):
        on = self.var.get() == self.keys[1]
        colour = self.COLOURS[self.keys[1] if on else self.keys[0]]
        r = (self.H - 2 * self.PAD) / 2 - 3
        cx = self._x0 + self.PAD + 3 + r + self._pos * (self.W - 2 * (self.PAD + 3 + r))
        cy = self.H / 2
        self.itemconfig(self._track, outline=colour)
        for i, item in enumerate(self._glow):        # soft halo: filled discs, dimmer as they grow
            g = r + 3 + 3 * i
            self.coords(item, cx - g, cy - g, cx + g, cy + g)
            self.itemconfig(item, fill=mix_colour(colour, UI_BG, 0.55 + 0.15 * i))
        self.coords(self._thumb, cx - r, cy - r, cx + r, cy + r)
        self.itemconfig(self._thumb, fill=colour)
        self.coords(self._core, cx - r / 2, cy - r / 2, cx + r / 2, cy + r / 2)
        # the active cube's name sits on the free side of the track
        self.coords(self._label, self._x0 + self.W * (0.36 if on else 0.64), cy)
        self.itemconfig(self._label, text=self.keys[1 if on else 0].upper(), fill=colour)
        for i, item in enumerate(self._pics):
            self.itemconfig(item, image=self._icons[self.keys[i]][0 if (i == 1) == on else 1])
        self.tag_raise(self._thumb); self.tag_raise(self._core)

    def _animate(self, step=0):
        target = 1.0 if self.var.get() == self.keys[1] else 0.0
        self._pos += (target - self._pos) * 0.45
        if abs(target - self._pos) < 0.02 or step > 12:
            self._pos = target
        self._draw()
        if self._pos != target:
            self.after(16, self._animate, step + 1)


def build_action_bar(bottom, buttons, primary, on_hide_box):
    """The controls pinned under a tab, Cubes-style, used by Flames too so
    the tabs match: one row - the secondary buttons (compact), the primary
    action, and the 'Hide box' toggle. The activity log lives in the Log tab.
    Returns (primary_button, box_button)."""
    row = tk.Frame(bottom, bg=UI_BG)
    row.pack(fill="x", pady=(12, 0))
    for text, command in buttons:
        b = OverlayApp._button(row, text, command, UI_BUTTON, UI_TEXT)
        b.config(padx=8)
        b.pack(side="left", expand=True, fill="x", padx=(0, 6))
    primary_button = OverlayApp._button(row, primary[0], primary[1], UI_PRIMARY, UI_BG)
    primary_button.pack(side="left", expand=True, fill="x", padx=(0, 6))
    box_button = OverlayApp._button(row, "Hide box", on_hide_box, UI_BUTTON, UI_TEXT)
    box_button.config(padx=8)
    box_button.pack(side="left")
    return primary_button, box_button


HELP_SECTIONS = (
    ("Flames  (Combat Power reset dialog)", (
        "1. In the game, open the reset dialog for the item (Reset x1 or Reset x3).",
        "2. Press Locate (F7): the box snaps onto the AFTER Combat Power number(s). Or press Region (F8) and drag a box over the number yourself.",
        "3. Click into the game and press F9. Each reset is one left click + Enter presses; the app then waits for the number to redraw, reads it, and goes again.",
        "4. It stops with the sound the moment a positive change (+number) appears, and says how many resets it took. Discord gets a ping with a screenshot if enabled.",
        "F9 again stops. F10 mutes, F11 records your own message, F12 puts the beep back. Hide box hides the on-screen box.",
    )),
    ("Glowing cubes  (Potential window)", (
        "1. Open the item's Potential window and select the Glowing cube in the material row (the cyan-highlighted slot).",
        "2. Cube type: Glowing. Press Locate (F7): the box lands on the three Potential lines.",
        "3. Set what you are looking for (see 'Cubes: the goals' below). Tick one goal or several - any one of them being met stops the run.",
        "4. Click into the game and press F9. The current lines are read first (a match is never rolled away); then click + Enter, wait for the new lines, read, repeat.",
        "5. It stops with the sound on a match, when no cube is highlighted any more (out of cubes), or if the panel stops changing.",
    )),
    ("Bright cubes  (BEFORE / AFTER reset dialog)", (
        "1. Open the Bright cube reset dialog. Reset x1 (one AFTER card) and Reset x3 (three AFTER cards) both work.",
        "2. Cube type: Bright. Press Locate (F7): every AFTER card gets a box, and the Remaining count is found too. Start re-locates automatically, so switching x1 / x3 is fine.",
        "3. Set your goal the same way as for Glowing. Click into the game and press F9: it presses Reset, waits for the cards to redraw, and reads every AFTER card on its own (each shows its lines, totals and progress).",
        "4. On a match it STOPS WITHOUT pressing anything - the match is showing in the AFTER card it names. Pick that card in the game and close the dialog to keep it (pressing Reset would roll it away).",
        "5. It also stops when Remaining drops below what one press uses (1 for Reset x1, 3 for Reset x3).",
    )),
    ("Cubes: the goals", (
        "The list: each goal is a row - '+ Add a goal' adds another, Remove deletes one, and the picker on the row chooses its kind. Any mix, and the same kind as many times as you like, e.g. Reach a total twice for 'Attack Power >= 30% OR Magic Attack >= 30%'.",
        "Reach a total: one stat and a minimum, e.g. STR >= 30%. All three lines of that stat are added up (All Stats lines too, if the checkbox below is on) and the run stops when the sum reaches the minimum.",
        "Combination of stats: tick the stats you would accept, then pick how many of the 3 lines must come from that set (1, 2 or 3). Example: tick STR and All Stats, need 2 - STR 12% + All Stats 6% + Speed 4% is a match.",
        "Lines per stat: rows of [stat] x [1 / 2 / 3]. Each row says how many lines of that stat the item must have; '+ Add a stat' adds a row (up to 3 rows, 3 lines in total). Example: LUK x2 + All Stats x1 matches only an item with two LUK lines and one All Stats line.",
        "Each goal keeps its own legendary setting, even inside an AND group - 'STR >= 33% with 2 legendary lines AND 2 lines of STR at any tier' means exactly that.",
        "Legendary: each goal has its own any / 2+ / all 3 setting - how many of the three lines the ITEM must show at legendary tier, on top of the goal itself. It is not a filter: with '2+ legendary' an item of 13% + 10% + 10% STR still counts as 33%, it just also has to show two legendary lines.",
        "All Stats counts as STR / DEX / INT / LUK: with this on, an All Stats line counts as a line of each base stat for Reach a total and Lines per stat.",
        "Reset: puts every Looking for control back to its default (the cube type stays).",
        "Presets: goal, cube type and the All Stats setting are saved per item name; pick one from the PRESET menu to load it, Save as... to store the current settings, Delete to remove it.",
        "Every goal after the first starts with its own OR / AND joining it to the goal above. AND binds tighter than OR, as usual: goals chained by AND form a group that must all hold, and the groups are alternatives. 'A OR B AND C' means A OR (B AND C), and the brackets are shown in the 'Stop when' line and in the progress lines.",
    )),
    ("Settings and Log", (
        "Settings: Discord alerts per tab (webhook + user ID), and the detection sound - mute, record your own message, volume, test.",
        "Log: everything both tabs did, with timestamps - why a run stopped, what was read, hits.",
    )),
)


UPDATE_LOG = (
    ("2026-09-30", (
        "Cubes: when a roll matches, the goal that actually matched is the one highlighted - with several goals, knowing that something matched was not the same as knowing which one.",
        "Cubes: a goal's legendary setting is a requirement on the item, not a filter on what counts - an item of 13% + 10% + 10% STR now reads as 33% and separately has to show the legendary lines you asked for.",
        "Cubes: each goal keeps its own legendary setting inside an AND group, instead of all of them taking the strictest.",
        "Cubes: a freshly rolled card is drawn dimmer for about half a second, and the app was throwing that text away and waiting for it to brighten. Brightness is now judged relative to the card, which more than halves the time to a correct read (0.86s to 0.36s, measured on a recording).",
        "Cubes: the wait for the stale repaint is Bright only - Glowing does not repaint the old lines, so it no longer pays for a wait it never needed.",
        "Cubes: the app no longer looks at the panel for the first 0.3s after a roll - the game repaints the PREVIOUS roll's lines there, and they read perfectly as the wrong roll.",
        "Cubes: the app learns a line the moment it reads it cleanly twice - line by line, so the good lines beside a garbled one are learned too, and never on the strength of a single reading.",
        "Cubes: a legendary Skill MP Cost line of -15% or -30% is no longer refused as impossible. Both are real - they turn up on items of a different level, alongside 9% stat lines where -17%/-35% come with 10% ones - and they were being thrown away 46 times in one log.",
        "Cubes: Glowing works out for itself how long to pause before pressing. A fixed pause could not win - it is paid on every roll, including the ones that would have landed anyway - so it now starts at nothing, grows whenever a press is refused and creeps back down whenever one lands.",
        "Cubes: Glowing pauses for a moment before its first press. The game was refusing almost every first press (8% landed, against 98% on Bright), and each refusal cost about a second.",
        "The window opens where you last closed it, instead of in the middle of the screen every time.",
        "Cubes: a run no longer stops saying there are no cubes left when there are - the highlight on the selected slot pulses, and catching it dim read as nothing selected. It is now checked twice before a run stops.",
        "Cubes: a run no longer stops for nothing when the game is still refusing presses - after a roll it ignores the next one for about a second, and each retry now waits longer than the last instead of all three landing inside that window.",
        "Log: everything both tabs print is now also written to log.txt next to the app, so a run can be looked at after the window is closed.",
        "Cubes: stat lines are recognised by their picture instead of read letter by letter - the game draws them in a fixed font, so a line the app has seen before is a lookup that takes no time and cannot be misread. Anything new still goes to the OCR and joins the table afterwards.",
        "Cubes: the roll loop is the one from the build that was fast - press, wait for the picture to change, wait for it to hold still, read, check. Everything piled on top of it that cost time per roll is gone; the checks that only mark a bad read, the pictures and the log stay.",
        "Cubes: the roll loop is back to its simple shape - press, wait for the picture to change, wait for it to hold still, read, check. The blink detector, repeat check, icon gate, overlapped read and press pause are gone: each was fixing a symptom of the one before, and together they cost more than they saved. The checks that catch bad reads stay.",
        "Cubes: a short pause before each press, so the click is not swallowed by the tail of the last roll's animation - a swallowed press cost a full no-change wait before it was sent again.",
        "Cubes: a single dim frame is no longer mistaken for the panel blinking out - that was being counted as a roll, which then 'repeated itself' and cost a wait on nearly every roll.",
        "Cubes: every saved picture now has a '_game' picture beside it - a wider shot of the screen at that moment, so what the app read can be checked against what the game was showing.",
        "Cubes: a short stat name that is not one of STR / DEX / INT / LUK / DEF is refused outright - misreads like 'QEN', 'CEs' and 'STF' were passing as unknown lines.",
        "Cubes: a panel that comes back showing the same lines is not counted as a roll any more - one press was being counted as two, the second being the tail of the first one's animation.",
        "Cubes: the app waits longer before deciding a press was dropped (3x your slowest redraw, at least 0.6s). It was re-pressing on merely slow rolls, which spends a cube and can roll away a result you never saw.",
        "Cubes: a panel whose lines will not read is re-read a few times and then the run STOPS - it no longer keeps pressing, which was spending cubes on rolls nobody could see.",
        "Cubes: a line with no number in it (like 'HP Recovery Items and Skills..') is no longer mistaken for a half-drawn panel - that was costing every such roll an extra read.",
        "Cubes: for lines written with a minus in game (Skill Cooldowns -2 sec, Skill MP Cost -17%) type just the number - 2 and -2 mean the same thing.",
        "Cubes: a stat name that is nearly right but not quite ('Gtiax MP', 'WNT', 'Bass Darnage') is either corrected to the real line or refused outright, so a broken read cannot pass as a roll.",
        "Cubes: a value the game cannot give at that tier is refused - a unique INT line can only be 9% or 10%, so a read of 70% is treated as a misread and the panel is read again.",
        "Cubes: goals joined by AND share the strictest legendary setting among them, so the two halves of a group can no longer disagree about which lines count.",
        "Cubes: AND binds tighter than OR now, the way it normally does - goals chained by AND form a group that must hold together, and the groups are alternatives. The 'Stop when' line and the progress lines put brackets round each group.",
    )),
    ("2026-09-28", (
        "Cubes: a small picture of the panel (about 6 KB, in debug_captures) is kept whenever a read looks doubtful and whenever a hit is found - 120 of each kind, so hits are never pushed out by a run of doubtful reads.",
        "Log tab: a run starts with a block naming the version, cube type, boxes and goal, and every roll records what each card read plus how long each stage took - enough to diagnose a bad run from a paste.",
        "Cubes (x3): 'has the panel finished drawing?' is judged on the cards themselves now - the moving game background between them was being counted as the text changing.",
        "Cubes: a match now has to survive a second read before the run stops, so a panel caught mid-draw can never end a run on lines that were never there.",
        "Cubes: the app waits for every card's tier icons (drawn before the text) before reading, which adapts to a slow client instead of guessing a delay.",
        "Cubes: a Reset x3 panel gets a moment to draw before the app looks at it - three cards appear more slowly than one.",
        "Cubes (x3 especially): the app now waits for the text itself to stop changing before reading, instead of guessing from raw pixels - no more reading three cards mid-fade and rolling on nonsense.",
        "Cubes: a line is only read once the panel is fully drawn - text still fading in was being read as nonsense ('Max MP +10%' as 'htax MIF +4701%').",
        "Cubes: a percentage no line can give (over 60%) is refused instead of counted, so a broken read can never fake a hit.",
    )),
    ("2026-09-27", (
        "Cubes: every stat line the app reads is remembered by its pixels, so a line it has seen before costs nothing to read again - a roll of familiar lines skips Tesseract entirely (the roll line in the Log shows the hit rate).",
        "Cubes: Glowing rolls on one click + one Enter (Bright still needs two), and a dropped press is re-sent after a wait learned from your own redraw times instead of a flat second.",
        "Cubes are faster again: the read starts while the panel is still settling, the Remaining count is read once every 10 rolls instead of every roll, and a roll without enough legendary lines is skipped without reading at all when the goal needs legendary.",
    )),
    ("2026-09-26", (
        "Cubes: the 'Stop when' line brackets mixed OR / AND so it cannot be misread - '(A OR B) AND C', and the progress lines under TOTAL carry the OR / AND too.",
        "Cubes: 'Looking for' is a list of goals - add as many as you like, any mix, and the same kind more than once (e.g. Attack Power >= 30% OR Magic Attack >= 30%). Each goal has its own OR / AND and its own legendary rule.",
    )),
    ("2026-09-25", (
        "Hits name every goal that was met and how: 'Skill Cooldowns total 2 sec (goal 2 sec) + 2 x STR (2 from All Stats)' instead of just the first one.",
        "Cubes: a stat name the OCR garbles by a letter or two ('Baoss Damage') is snapped back to the real stat, so the line counts toward your goal instead of being ignored.",
    )),
    ("2026-09-24", (
        "Cubes: an OR / AND between each pair of ticked goals, so three goals can be 'A OR B AND C' (read left to right), and Swap reorders them so any two can be joined.",
    )),
    ("2026-09-21", (
        "Cubes are much faster: press once, roll on the seen change, re-press after 1 s without one; no 1.5 s stall per roll on Glowing; Bright reads its 3 cards and the Remaining count in parallel and starts in ~0.1 s instead of ~3 s.",
        "Cubes: Reset button for Looking for; Lines per stat always shows one row; Reset x3 stops when Remaining is under 3.",
        "Updates tab (this one) and a Help card explaining every goal, Legendary and All Stats.",
        "Cubes: the legendary requirement on each goal is any / 2+ / all 3 lines instead of a checkbox.",
        "Cubes: presets - goal, cube type and All Stats setting saved per item.",
        "Help tab: how to use Flames, Glowing cubes and Bright cubes.",
        "Window is wider (720) so three Potential cards fit, each with its own goal progress.",
        "Reopens on the tab used last time; single-column Cubes view no longer collapses.",
        "No console flash from the Tesseract check on startup.",
    )),
    ("2026-09-20", (
        "Cubes (Bright): Reset x3 reads and checks every AFTER card side by side; cards are re-located on every Start; stops when Remaining reads 0.",
        "Cubes: cube type is a slide switch with the cube pictures; the tab takes the cube's colour; Total shown inside the Potential card.",
        "Cubes: goals - Reach a total, Combination (N of 3 lines from a set) and Lines per stat (add-able rows) can be ticked together and combine with OR; 'all legendary' per goal; 'All Stats counts as STR/DEX/INT/LUK' checkbox.",
        "Cubes: one cube = click + Enter + Enter, then wait for the panel to blink out and come back before reading; retries the press twice before 'panel did not change'; stops the instant a match is found.",
        "Flames: presses like Cubes (click + Enters as one sequence, then wait for the redraw); counts resets by observed changes and reports how many a hit took; F7 auto-locate 3x faster with a full-resolution fallback.",
        "Settings and Log are tabs; Discord alerts per tab; volume slider for the detection sound; Hide box on the button row.",
    )),
    ("2026-09-19", (
        "One window with Flames / Cubes tabs; shared header with logo, name and version; fixed window size across tabs.",
        "Cubes tab: F7 finds the Potential panel, F9 cubes until the target appears; reads the tier of each line from its icon colour and shows it as a colour square.",
        "Cubes: stat, minimum and tier picked from menus; lines with a unit ('Skill Cooldowns -2 sec'); Item Drop Rate and Mesos Obtained added; match on the item's total for a stat.",
        "Cubes: stops when the selected cube runs out.",
        "Single-file launch cut from 2.6 s to 1.5 s; build version shown in the UI.",
    )),
    ("v1.23  (2026-09-19)", (
        "Removed the 'im bored' video feature and its bundled assets.",
    )),
    ("v1.22  (2026-09-18)", (
        "Private Discord hit alerts: webhook + user ID in Settings, screenshot attached, setup explained in the app.",
    )),
    ("v1.18 - v1.21  (2026-09-15)", (
        "Tesseract replaced by a template-matching digit classifier as the primary OCR path.",
        "Every launch re-checks the previous run's debug captures; likely-missed and confirmed detections are captured for recalibration.",
        "Colour-based digit contrast and a retry on the confirm read.",
    )),
    ("Earlier  (2026-09-12)", (
        "F7 auto-locate: finds the Combat Power Change panel, snaps the box and glides the cursor to Reset.",
        "F8 click-drag region selection; Hide box / Show box toggle; DPI-aware cursor placement.",
        "Compact dark control window, terminal-free Windows launcher, smaller exe (headless OpenCV + UPX).",
        "F9 pauses OCR and detection audio when off; detection only on +number results.",
    )),
)


def build_help_tab(host):
    """The Help tab: how to use each mode, as short numbered steps."""
    build_sections_tab(host, HELP_SECTIONS)


def build_sections_tab(host, sections):
    """A scrollable tab of cards: one titled card per (title, lines) section."""
    canvas = tk.Canvas(host, bg=UI_BG, highlightthickness=0, bd=0)
    vbar = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=vbar.set)
    vbar.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    body = tk.Frame(canvas, bg=UI_BG, padx=24, pady=8)
    win = canvas.create_window((0, 0), window=body, anchor="nw")
    body.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
    wrap = APP_WIDTH - 110
    for title, steps in sections:
        card = OverlayApp._card(body)
        card.pack(fill="x", pady=(0, 12))
        tk.Label(card, text=title, fg=UI_TEXT, bg=UI_SURFACE, font=("Segoe UI", 12, "bold"),
                 anchor="w").pack(fill="x", padx=16, pady=(12, 4))
        for step in steps:
            tk.Label(card, text=step, fg=UI_MUTED, bg=UI_SURFACE, anchor="w", justify="left",
                     wraplength=wrap, font=("Segoe UI", 10)).pack(fill="x", padx=16, pady=(0, 6))
        tk.Frame(card, bg=UI_SURFACE, height=6).pack()

    def wheel(event):
        canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
    widgets = [body, canvas]
    for card in body.winfo_children():
        widgets.append(card)
        widgets.extend(card.winfo_children())
    for w in widgets:
        w.bind("<MouseWheel>", wheel, add="+")


def build_log_tab(host):
    """The Log tab: every line from both tabs' activity logs, in order, tagged
    with the tab it came from. Returns the append(line) callable."""
    body = tk.Frame(host, bg=UI_BG, padx=24, pady=8)
    body.pack(fill="both", expand=True)
    card = OverlayApp._card(body)
    card.pack(fill="both", expand=True)
    tk.Label(card, text="Activity from both tabs", fg=UI_TEXT, bg=UI_SURFACE,
             font=("Segoe UI", 11, "bold"), anchor="w").pack(fill="x", padx=14, pady=(8, 2))
    text = tk.Text(card, bg=UI_SURFACE, fg=UI_MUTED, selectbackground=UI_BORDER, selectforeground=UI_TEXT,
                   highlightthickness=0, borderwidth=0, wrap="word", width=1, font=("Segoe UI", 10),
                   state="disabled")
    scroll = ttk.Scrollbar(card, command=text.yview)
    scroll.pack(side="right", fill="y", pady=(0, 10))
    text.config(yscrollcommand=scroll.set)
    text.pack(fill="both", expand=True, padx=(14, 0), pady=(0, 10))

    def append(line):
        try:                        # the window keeps 500 lines; the file keeps the lot
            with io.open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + chr(10))   # chr(10): one newline, written as it comes
        except Exception:
            pass                    # a log that cannot be written must not stop a run
        if not text.winfo_exists():
            return
        text.config(state="normal")
        text.insert(tk.END, line + "\n")
        if int(text.index("end-1c").split(".")[0]) > 500:      # ponytail: keep the last 500 lines
            text.delete("1.0", "2.0")
        text.config(state="disabled")
        text.yview_moveto(1)
    return append


class CubesApp:
    """The Cubes tab: locate the Potential panel (F7) or draw a box on its
    three stat lines (F8), then read them (F9 or the button). No spam, no
    detection loop - a read happens only when asked. Same stop() contract
    as OverlayApp so the tabbed shell treats both modes alike."""
    COLOR = UI_ACCENT
    BORDER = 4          # visible frame width; the frame sits OUTSIDE the capture region
    HANDLE = 10         # corner squares you drag to resize
    MIN_SIZE = 40

    def __init__(self, host, discord=None, discord_modes=None, audio=None, mirror=None):
        self.host = host
        self._audio = audio
        self._mirror = mirror or (lambda line: None)
        self.root = host.winfo_toplevel()
        self.discord = discord
        self._discord_modes = discord_modes or (lambda: {"cubes": False})
        self._activation_target = None
        self._shown_panel = 0
        self.region = self._load_region()
        self.label_box = self._load_label_box()   # where F7 last found "Potential"; None after a manual F8 box
        # Bright 'Reset x3' shows three AFTER cards: every one is read before the next
        # roll. panels = one box per card; region = their union (the overlay box).
        self.profile = active_cube_profile()
        self.panels = self._load_panels() or ([tuple(self.region)] if self.region else [])
        if self.profile.pick_label != "rightmost":     # several cards only exist on the Bright reset dialog
            self.panels = self.panels[:1]
        self.count_box = self._load_box("count")      # the Remaining pill, located by F7 (Bright)
        self.cp_boxes = []                            # Combat Power number per AFTER card, located by F7 (Bright)
        self.cps = []                                 # ...and what each said last read ('+123' or None)
        self._settle_capped = 0                       # rolls where the panel never fully stopped moving
        self._templates = _load_line_templates()      # line picture -> the (stat, value) it says
        self._new_templates = 0
        self._pending = {}                            # seen once; a second agreeing read promotes it
        self._cache_hits = self._cache_misses = 0
        self.lines = []
        self._running = True
        self._selector = None
        self._requests = queue.Queue()
        self.box_visible = True           # Hide box: purely visual, reads still use self.region
        self.looping = False              # F9: cube -> read -> check, until the target shows up
        self.target = None                # parsed by parse_potential_target
        self.beep_enabled = True
        self.tiers = [None, None, None]   # per line, see read_potential_tiers
        self.rolls = 0
        self._mouse = MouseLock()
        self._loop_thread = None
        self._build(host)
        def register_hotkeys():           # off the UI thread - see OverlayApp.run for why
            for key, action in (("f7", self._auto_locate), ("f8", self._start_selection),
                                ("f9", self._toggle_loop), ("f10", self._toggle_beep)):
                keyboard.add_hotkey(key, self._requests.put, args=(action,), suppress=True, trigger_on_release=True)
        threading.Thread(target=register_hotkeys, daemon=True, name="hotkeys").start()
        self._tick()

    # ---- UI ------------------------------------------------------------
    def _build(self, host):
        shell = tk.Frame(host, bg=UI_BG, padx=24, pady=8)
        shell.pack(fill="both", expand=True)
        self._outer = shell
        # Buttons pinned at the bottom; everything else scrolls above them, so ticking
        # several goal kinds can't push Start off the window (the window height is fixed).
        bottom = tk.Frame(shell, bg=UI_BG)
        bottom.pack(side="bottom", fill="x")
        canvas = tk.Canvas(shell, bg=UI_BG, highlightthickness=0, bd=0)
        vbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        outer = tk.Frame(canvas, bg=UI_BG)
        win = canvas.create_window((0, 0), window=outer, anchor="nw")
        outer.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))

        def wheel(event):
            canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
        # Tk only delivers wheel events to the widget under the cursor, so bind on
        # every descendant; re-run after sections are re-packed.
        def bind_wheel(widget=None):
            widget = widget or outer
            widget.bind("<MouseWheel>", wheel, add="+")
            for child in widget.winfo_children():
                bind_wheel(child)
        self._bind_wheel = bind_wheel
        card = OverlayApp._card(outer)
        card.pack(fill="x")
        cube_row = tk.Frame(card, bg=UI_SURFACE)
        cube_row.pack(fill="x", padx=14, pady=(10, 6))
        tk.Label(cube_row, text="CUBE TYPE", fg=UI_MUTED, bg=UI_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 14))
        self._cube_var = tk.StringVar(value=next((k for k, v in CUBE_PROFILES.items() if v is self.profile), CUBE_TYPE_DEFAULT))
        self._cube_toggle = CubeToggle(cube_row, self._cube_var, tuple(CUBE_PROFILES))
        self._cube_toggle.pack(side="left", padx=(0, 12))
        self._cube_note = tk.Label(cube_row, text="", fg=UI_PRIMARY, bg=UI_SURFACE, font=("Segoe UI", 9))
        self._cube_note.pack(side="left")
        tk.Label(card, text="POTENTIAL", fg=UI_MUTED, bg=UI_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=14, pady=(0, 2))
        # One column per AFTER card (Bright Reset x3 shows three); only as many
        # as F7 found are visible. Each: header, three lines with a tier square,
        # and that card's own totals.
        cols_frame = tk.Frame(card, bg=UI_SURFACE)
        cols_frame.pack(fill="x", padx=14)
        self._cols_frame = cols_frame
        self._cols = []
        for k in range(3):
            col = tk.Frame(cols_frame, bg=UI_SURFACE)
            head = tk.Label(col, text=f"AFTER #{k + 1}", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 9, "bold"),
                            anchor="w")
            head.pack(fill="x", pady=(0, 2))
            lines, dots = [], []
            for _ in range(3):
                row = tk.Frame(col, bg=UI_SURFACE)
                row.pack(fill="x", pady=(0, 2))
                dot = tk.Canvas(row, width=12, height=12, bg=UI_SURFACE, highlightthickness=0)
                dot.pack(side="left", padx=(0, 8))
                dot_id = dot.create_rectangle(1, 1, 11, 11, fill=UI_SURFACE, outline=UI_BORDER)
                lbl = tk.Label(row, text="-", fg=UI_TEXT, bg=UI_SURFACE, font=("Segoe UI", 13, "bold"), anchor="w")
                lbl.pack(side="left", fill="x", expand=True)
                lines.append(lbl)
                dots.append((dot, dot_id))
            tk.Label(col, text="TOTAL", fg=UI_MUTED, bg=UI_SURFACE,
                     font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x", pady=(8, 2))
            total = tk.Label(col, text="-", fg=UI_TEXT, bg=UI_SURFACE, font=("Segoe UI", 12, "bold"),
                             anchor="w", justify="left")
            total.pack(fill="x")
            # One label per goal, so the one that is actually met can be the
            # only thing highlighted.
            steps = tk.Frame(col, bg=UI_SURFACE)
            steps.pack(fill="x")
            self._cols.append({"frame": col, "head": head, "lines": lines, "dots": dots,
                               "total": total, "steps": steps, "step_labels": []})
        self._line_labels, self._line_dots = self._cols[0]["lines"], self._cols[0]["dots"]
        self._total_label = self._cols[0]["total"]
        self._status = tk.Label(card, text="", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 9), anchor="w")
        self._status.pack(fill="x", padx=14, pady=(4, 10))
        self.results = []
        self._layout_columns()

        goal = OverlayApp._card(outer)
        goal.pack(fill="x", pady=(12, 0))
        saved = self._load_target()
        # Labels the run, nothing more - see CUBE_ITEMS.
        item_row = tk.Frame(goal, bg=UI_SURFACE)
        item_row.pack(fill="x", padx=14, pady=(10, 0))
        tk.Label(item_row, text="ITEM", fg=UI_MUTED, bg=UI_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 10))
        self._item_var = tk.StringVar(
            value=saved["item"] if saved.get("item") in CUBE_ITEMS else CUBE_ITEM_NONE)
        self._item_menu = ttk.OptionMenu(item_row, self._item_var, self._item_var.get(),
                                         *CUBE_ITEMS, style="Cubes.TMenubutton")
        self._item_menu.pack(side="left", fill="x", expand=True)
        self._item_menu["menu"].config(bg=UI_SURFACE, fg=UI_TEXT, activebackground=UI_BUTTON,
                                       activeforeground=UI_TEXT, font=("Segoe UI", 10), bd=0)
        # Added after the menu is built, so constructing it does not fire a parse
        # against goal rows that do not exist yet.
        self._item_var.trace_add("write", lambda *_: self._parse_target())
        self._all_stats_var = tk.BooleanVar(value=bool(saved.get("all_stats", True)))
        tk.Checkbutton(goal, text="All Stats counts as STR / DEX / INT / LUK", variable=self._all_stats_var,
                       bg=UI_SURFACE, fg=UI_MUTED, selectcolor=UI_BG, activebackground=UI_SURFACE,
                       activeforeground=UI_TEXT, highlightthickness=0, font=("Segoe UI", 9),
                       anchor="w").pack(fill="x", padx=14, pady=(8, 0))
        self._all_stats_var.trace_add("write", lambda *_: self._parse_target())
        # Presets: the whole "Looking for" section saved under a name (one per item).
        preset_row = tk.Frame(goal, bg=UI_SURFACE)
        preset_row.pack(fill="x", padx=14, pady=(6, 2))
        tk.Label(preset_row, text="PRESET", fg=UI_MUTED, bg=UI_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 10))
        self._preset_var = tk.StringVar(value="")
        self._preset_menu = ttk.OptionMenu(preset_row, self._preset_var, "", style="Cubes.TMenubutton")
        self._preset_menu.pack(side="left", fill="x", expand=True)
        self._preset_menu["menu"].config(bg=UI_SURFACE, fg=UI_TEXT, activebackground=UI_BUTTON,
                                         activeforeground=UI_TEXT, font=("Segoe UI", 10), bd=0)
        for text, cmd in (("Save as...", self._save_preset), ("Delete", self._delete_preset),
                          ("Reset", self._reset_target)):
            b = OverlayApp._button(preset_row, text, cmd, UI_BUTTON, UI_TEXT)
            b.config(padx=8, pady=4)
            b.pack(side="left", padx=(8, 0))
        tk.Label(goal, text="LOOKING FOR", fg=UI_MUTED, bg=UI_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=14, pady=(6, 2))
        stat_names = [name for name, _, _ in POTENTIAL_STATS]
        style = ttk.Style(self.root)
        style.configure("Cubes.TMenubutton", background=UI_BG, foreground=UI_TEXT, arrowcolor=UI_ACCENT,
                        font=("Segoe UI", 11), padding=(10, 6), borderwidth=0)
        style.map("Cubes.TMenubutton", background=[("active", UI_BUTTON)])
        self._stat_names = stat_names
        # A list of goals, in order. Any number, any mix of the three kinds - so
        # "Attack Power >= 30% OR Magic Attack >= 30%" is two goals of the same
        # kind. Each goal carries its own OR / AND to the goal above it.
        self._goal_rows = []
        self._goals_box = tk.Frame(goal, bg=UI_SURFACE)
        self._goals_box.pack(fill="x", padx=14, pady=(0, 4))
        self._add_goal_button = OverlayApp._button(goal, "+ Add a goal", lambda: self._add_goal(), UI_BUTTON, UI_TEXT)
        self._add_goal_button.pack(anchor="w", padx=14, pady=(2, 6))
        # Wrapped: a handful of goals makes a sentence far wider than the
        # window, and an unwrapped label just loses the end of it.
        self._target_label = tk.Label(goal, text="", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 9),
                                      anchor="w", justify="left", wraplength=APP_WIDTH - 110)
        self._target_label.pack(fill="x", padx=14, pady=(0, 10))
        for item in self._goals_from_saved(saved):
            self._add_goal(item)
        if not self._goal_rows:
            self._add_goal()

        self._loop_button, self._box_button = build_action_bar(
            bottom, [("Locate (F7)", self._auto_locate), ("Region (F8)", self._start_selection),
                     ("Read", self._read)], ("Start (F9)", self._toggle_loop), self._toggle_box)
        self._cube_var.trace_add("write", lambda *_: self._set_cube_type())
        self._set_cube_type()
        self._parse_target()
        self._refresh_presets()
        self._bind_wheel()
        # Same overlay as Flames: a click-through-transparent window with a
        # coloured frame you drag to move and corner handles you drag to
        # resize. The frame is drawn outside the capture region so it is never
        # in the crop the OCR reads.
        self.overlay = tk.Toplevel(self.root)
        self.overlay.overrideredirect(True)
        self.overlay.attributes("-topmost", True)
        self.overlay.attributes("-transparentcolor", "black")
        self.overlay.configure(bg="black")
        self._canvas = tk.Canvas(self.overlay, bg="black", highlightthickness=0, cursor="fleur")
        self._canvas.pack()
        self._rect = self._canvas.create_rectangle(0, 0, 0, 0, outline=self.COLOR,
                                                   width=self.BORDER * 2, fill="black", tags="border")
        self._handles = {c: self._canvas.create_rectangle(0, 0, 0, 0, fill=self.COLOR, outline="",
                                                          tags=("handle", f"handle_{c}"))
                         for c in ("nw", "ne", "sw", "se")}
        self._drag = {}
        self._canvas.tag_bind("border", "<ButtonPress-1>", self._on_move_press)
        self._canvas.tag_bind("border", "<B1-Motion>", self._on_move_drag)
        self._canvas.tag_bind("border", "<ButtonRelease-1>", self._on_release)
        for c in self._handles:
            self._canvas.tag_bind(f"handle_{c}", "<ButtonPress-1>", lambda e, c=c: self._on_resize_press(e, c))
            self._canvas.tag_bind(f"handle_{c}", "<B1-Motion>", self._on_resize_drag)
            self._canvas.tag_bind(f"handle_{c}", "<ButtonRelease-1>", self._on_release)
        self._sync_overlay()
        self._set_status("Ready." if self.region else
                         "No box yet - press F7 with the Potential window open, or F8 to draw one.")

    def _sync_overlay(self):
        if not self.region:
            self.overlay.withdraw()
            return
        left, top, w, h = self.region
        b, hs = self.BORDER, self.HANDLE
        W, H = w + 2 * b, h + 2 * b
        self.overlay.geometry(f"{W}x{H}+{left - b}+{top - b}")
        self._canvas.config(width=W, height=H)
        self._canvas.coords(self._rect, b, b, w + b, h + b)
        for c, item in self._handles.items():
            x = 0 if "w" in c else W - hs
            y = 0 if "n" in c else H - hs
            self._canvas.coords(item, x, y, x + hs, y + hs)
        if self.box_visible:
            self.overlay.deiconify()
        else:
            self.overlay.withdraw()

    # ---- drag to move, corners to resize (same scheme as OverlayApp) ----
    def _on_move_press(self, event):
        self._drag = {"mode": "move", "sx": event.x_root, "sy": event.y_root, "orig": tuple(self.region),
                      "panels": list(self.panels)}

    def _on_move_drag(self, event):
        d = self._drag
        if d.get("mode") != "move":
            return
        ox, oy, w, h = d["orig"]
        dx, dy = event.x_root - d["sx"], event.y_root - d["sy"]
        self.region = (ox + dx, oy + dy, w, h)
        self.panels = [(px + dx, py + dy, pw, ph) for (px, py, pw, ph) in d["panels"]]
        self.overlay.geometry(f"+{self.region[0] - self.BORDER}+{self.region[1] - self.BORDER}")

    def _on_resize_press(self, event, corner):
        self._drag = {"mode": "resize", "corner": corner, "sx": event.x_root, "sy": event.y_root,
                      "orig": tuple(self.region)}

    def _on_resize_drag(self, event):
        d = self._drag
        if d.get("mode") != "resize":
            return
        dx, dy = event.x_root - d["sx"], event.y_root - d["sy"]
        ox, oy, ow, oh = d["orig"]
        x1, y1, x2, y2 = ox, oy, ox + ow, oy + oh
        c = d["corner"]
        if "n" in c:
            y1 = min(y1 + dy, y2 - self.MIN_SIZE)
        if "s" in c:
            y2 = max(y2 + dy, y1 + self.MIN_SIZE)
        if "w" in c:
            x1 = min(x1 + dx, x2 - self.MIN_SIZE)
        if "e" in c:
            x2 = max(x2 + dx, x1 + self.MIN_SIZE)
        self.region = (x1, y1, x2 - x1, y2 - y1)
        self.panels = [self.region]            # a hand-resized box is one panel again
        self._sync_overlay()

    def _on_release(self, _event):
        if self._drag:
            self._drag = {}
            self._save_region()
            self._set_status(f"Box: {self.region}")

    def _set_status(self, text):
        self._status.config(text=text)
        self._log(text)

    def _log(self, message):
        """Append to the activity list (UI thread only - the loop thread
        already routes everything through _set_status via the request queue)."""
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}"
        self._mirror(line)
        widget = getattr(self, "_log_list", None)
        if widget is None or not widget.winfo_exists():
            return
        widget.config(state="normal")
        widget.insert(tk.END, line + "\n")
        widget.config(state="disabled")
        widget.yview_moveto(1)

    def _tint(self, colour):
        """Recolour every plain-background widget in the tab (frames, canvas,
        button rows) to the cube's tint; cards keep their own surface colour."""
        old = getattr(self, "_tint_colour", UI_BG)
        self._tint_colour = colour
        stack = [self.host]
        while stack:
            w = stack.pop()
            try:
                if str(w.cget("bg")) in (old, UI_BG) and w.winfo_class() != "Entry":
                    w.configure(bg=colour)
            except tk.TclError:
                pass
            stack.extend(w.winfo_children())

    def _set_cube_type(self):
        """Switch the active profile: which label F7 anchors on and where the
        lines/icons/cube row sit. Persisted so the readers pick it up too."""
        key = self._cube_var.get()
        self.profile = CUBE_PROFILES.get(key, CUBE_PROFILES[CUBE_TYPE_DEFAULT])
        self._cube_note.config(text="")
        # Several cards only exist on the Bright Reset x3 dialog: any other cube
        # type is one panel until F7 says otherwise.
        if self.profile.pick_label != "rightmost" and len(self.panels) > 1:
            self.panels = [tuple(self.region)] if self.region else []
            self.results = []
        if self.profile.pick_label != "rightmost":
            self.cp_boxes = []
        if hasattr(self, "_target_label"):
            self._parse_target()         # the Combat Power goal is Bright-only
        if hasattr(self, "_cols"):
            self._layout_columns()
        self._tint(CUBE_TINTS.get(key, UI_BG))
        try:
            data = json.loads(MODE_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        data["cube_type"] = key
        try:
            MODE_FILE.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            pass

    def _toggle_box(self):
        """Show/hide the on-screen box - visual only, like Flames' Hide box:
        reads screenshot self.region directly and never need the overlay."""
        self.box_visible = not self.box_visible
        self._box_button.config(text="Hide box" if self.box_visible else "Show box")
        self._sync_overlay()

    def _tick(self):
        if not self._running:
            return
        while not self._requests.empty():
            self._requests.get_nowait()()
        self.root.after(int(RENDER_INTERVAL * 1000), self._tick)

    # ---- region ----------------------------------------------------------
    @staticmethod
    def _load_region():
        try:
            r = json.loads(CUBES_REGION_FILE.read_text(encoding="utf-8")).get("region")
            return tuple(int(v) for v in r) if r and len(r) == 4 else None
        except Exception:
            return None

    @staticmethod
    def _load_box(key):
        try:
            r = json.loads(CUBES_REGION_FILE.read_text(encoding="utf-8")).get(key)
            return tuple(int(v) for v in r) if r and len(r) == 4 else None
        except Exception:
            return None

    @staticmethod
    def _load_panels():
        try:
            ps = json.loads(CUBES_REGION_FILE.read_text(encoding="utf-8")).get("panels")
            return [tuple(int(v) for v in r) for r in ps if len(r) == 4] if ps else None
        except Exception:
            return None

    @staticmethod
    def _load_label_box():
        try:
            r = json.loads(CUBES_REGION_FILE.read_text(encoding="utf-8")).get("label")
            return tuple(int(v) for v in r) if r and len(r) == 4 else None
        except Exception:
            return None

    def _save_region(self):
        try:
            CUBES_REGION_FILE.write_text(json.dumps({"region": list(self.region) if self.region else None,
                                                     "panels": [list(p) for p in self.panels],
                                                     "count": list(self.count_box) if self.count_box else None,
                                                     "label": list(self.label_box) if self.label_box else None}),
                                         encoding="utf-8")
        except Exception:
            pass

    def _cubes_left(self):
        """False when the material row shows no cyan-highlighted slot - the
        selected cube type ran out. True if a highlight is there, and also
        True when we can't check (box placed by hand with F8, so no label
        position is known): never stop a run on a guess."""
        if self.profile.cubes_left == "count":
            if not self.count_box:
                return True
            try:
                img = _grab(self.count_box)
                big = img.resize((img.width * 4, img.height * 4), Image.LANCZOS)
                txt = pytesseract.image_to_string(big, config="--psm 7 -c tessedit_char_whitelist=0123456789").strip()
            except Exception:
                return True
            # Unreadable = don't stop on a guess; a clean count below what one
            # press uses (1 for Reset x1, 3 for Reset x3) = can't roll again.
            return not (txt.isdigit() and int(txt) < max(1, len(self.panels)))
        if not self.label_box:
            return True
        strip = self.profile.row_for(self.label_box)
        try:
            hsv = np.array(_grab(strip).convert("HSV")).astype(int)
        except Exception:
            return True
        cyan = (hsv[..., 0] > 120) & (hsv[..., 0] < 140) & (hsv[..., 1] > 120) & (hsv[..., 2] > 170)
        return int(cyan.sum()) >= CUBES_HIGHLIGHT_MIN_PX

    @staticmethod
    def _load_target():
        try:
            data = json.loads(CUBES_TARGET_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _describe(target):
        return target.describe()

    # ---- presets -------------------------------------------------------------
    def _target_dict(self):
        """Everything in 'Looking for' as plain data (a preset)."""
        return {"cube_type": self._cube_var.get(), "goals": self._goal_list(),
                "all_stats": bool(self._all_stats_var.get()),
                "item": self._item_var.get()}

    def _apply_target(self, data):
        """Set every 'Looking for' control (and the cube type) from a dict."""
        if data.get("cube_type") in CUBE_PROFILES:
            self._cube_var.set(data["cube_type"])
        self._all_stats_var.set(bool(data.get("all_stats", True)))
        if data.get("item") in CUBE_ITEMS:
            self._item_var.set(data["item"])
        for entry in list(self._goal_rows):
            entry["frame"].destroy()
        self._goal_rows.clear()
        for item in self._goals_from_saved(data):
            self._add_goal(item)
        if not self._goal_rows:
            self._add_goal()
        self._parse_target()

    @staticmethod
    def _load_presets():
        try:
            data = json.loads(CUBES_PRESETS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _store_presets(presets):
        try:
            CUBES_PRESETS_FILE.write_text(json.dumps(presets, indent=1), encoding="utf-8")
        except Exception:
            pass

    def _refresh_presets(self):
        presets = self._load_presets()
        menu = self._preset_menu["menu"]
        menu.delete(0, "end")
        for name in sorted(presets):
            menu.add_command(label=name, command=lambda n=name: self._load_preset(n))
        if self._preset_var.get() not in presets:
            self._preset_var.set("(none)" if presets else "(no presets yet)")

    GOAL_KINDS = (("total", "Reach a total"), ("combo", "Combination of stats"), ("perstat", "Lines per stat"),
                  ("cp", "Combat Power increase"))

    @staticmethod
    def _goals_from_saved(saved):
        """The saved goal list - or the same settings in the old one-of-each
        shape (modes / stat / min / combo / needs), so old files and presets
        keep working."""
        goals = saved.get("goals")
        if isinstance(goals, list) and goals:
            return [g for g in goals if isinstance(g, dict)]
        modes = saved.get("modes") if isinstance(saved.get("modes"), list) else [saved.get("mode", "total")]
        order = saved.get("order") if isinstance(saved.get("order"), list) else []
        order = [k for k in order if k in ("total", "combo", "perstat")]
        order += [k for k in ("total", "combo", "perstat") if k not in order]
        joins = saved.get("joins") if isinstance(saved.get("joins"), list) else [saved.get("join", "any")] * 2
        legendary = saved.get("legendary") if isinstance(saved.get("legendary"), dict) else {}
        out = []
        for key in order:
            if key not in modes:
                continue
            leg = legendary.get(key, 0)
            gap = len(out) - 1
            item = {"kind": key,
                    "join": "" if not out else str(joins[gap] if 0 <= gap < len(joins) else "any"),
                    "legendary": "3" if leg is True else str(leg)}
            if key == "total":
                item.update(stat=saved.get("stat"), min=saved.get("min", ""))
            elif key == "combo":
                item.update(combo=saved.get("combo", []), count=saved.get("count", 3))
            else:
                item.update(needs=saved.get("needs", {}))
            out.append(item)
        return out

    def _add_goal(self, data=None):
        """One goal in the list: its OR / AND to the goal above, the kind, the
        legendary rule, a Remove, and the body for that kind."""
        data = data if isinstance(data, dict) else {}
        kind = data.get("kind") if data.get("kind") in dict(self.GOAL_KINDS) else "total"
        entry = {"kind_var": tk.StringVar(value=dict(self.GOAL_KINDS)[kind]),
                 "leg_var": tk.StringVar(value=self._leg_value(data.get("legendary", 0))),
                 "join_var": None, "data": data}
        frame = tk.Frame(self._goals_box, bg=UI_SURFACE, highlightbackground=UI_BORDER, highlightthickness=1)
        frame.pack(fill="x", pady=(0, 6))
        entry["frame"] = frame
        head = tk.Frame(frame, bg=UI_SURFACE)
        head.pack(fill="x", padx=8, pady=(6, 2))
        if self._goal_rows:                      # not the first goal: OR / AND to the one above
            join = tk.StringVar(value="all" if str(data.get("join", "any")) == "all" else "any")
            entry["join_var"] = join
            for value, text in (("any", "OR"), ("all", "AND")):
                tk.Radiobutton(head, text=text, value=value, variable=join, bg=UI_SURFACE, fg=UI_TEXT,
                               selectcolor=UI_BG, activebackground=UI_SURFACE, activeforeground=UI_TEXT,
                               highlightthickness=0, font=("Segoe UI", 9, "bold")).pack(side="left")
            tk.Frame(head, bg=UI_BORDER, width=1, height=18).pack(side="left", padx=8, fill="y")
            join.trace_add("write", lambda *_: self._parse_target())
        titles = [t for _k, t in self.GOAL_KINDS]
        kind_menu = ttk.OptionMenu(head, entry["kind_var"], entry["kind_var"].get(), *titles,
                                   style="Cubes.TMenubutton")
        kind_menu.pack(side="left")
        kind_menu["menu"].config(bg=UI_SURFACE, fg=UI_TEXT, activebackground=UI_BUTTON, activeforeground=UI_TEXT,
                                 font=("Segoe UI", 10), bd=0)
        self._leg_box(head, entry["leg_var"], side="left", padx=(12, 0))
        remove = OverlayApp._button(head, "Remove", lambda e=entry: self._remove_goal(e), UI_BUTTON, UI_TEXT)
        remove.config(padx=6, pady=1, font=("Segoe UI", 8))
        remove.pack(side="right")
        entry["body"] = tk.Frame(frame, bg=UI_SURFACE)
        entry["body"].pack(fill="x", padx=8, pady=(0, 8))
        self._goal_rows.append(entry)
        self._build_goal_body(entry)
        entry["kind_var"].trace_add("write", lambda *_, e=entry: self._change_goal_kind(e))
        self._bind_wheel(frame)
        if hasattr(self, "_target_label"):
            self._parse_target()
        return entry

    def _change_goal_kind(self, entry):
        """The kind picker changed: keep the goal where it is, swap its body."""
        entry["data"] = {}
        for child in entry["body"].winfo_children():
            child.destroy()
        self._build_goal_body(entry)
        self._bind_wheel(entry["frame"])
        self._parse_target()

    def _remove_goal(self, entry):
        self._goal_rows.remove(entry)
        entry["frame"].destroy()
        if not self._goal_rows:              # the list is never empty
            self._add_goal()
        self._parse_target()

    def _build_goal_body(self, entry):
        """The controls for this goal's kind, inside its own frame."""
        title_to_key = {t: k for k, t in self.GOAL_KINDS}
        kind = title_to_key.get(entry["kind_var"].get(), "total")
        entry["kind"] = kind
        body, data, stat_names = entry["body"], entry.get("data") or {}, self._stat_names
        if kind == "total":
            row = tk.Frame(body, bg=UI_SURFACE)
            row.pack(fill="x")
            stat_var = tk.StringVar(value=data.get("stat") if data.get("stat") in stat_names else stat_names[0])
            min_var = tk.StringVar(value=str(data.get("min", "")))
            menu = ttk.OptionMenu(row, stat_var, stat_var.get(), *stat_names, style="Cubes.TMenubutton")
            menu.pack(side="left", fill="x", expand=True)
            menu["menu"].config(bg=UI_SURFACE, fg=UI_TEXT, activebackground=UI_BUTTON, activeforeground=UI_TEXT,
                                font=("Segoe UI", 10), bd=0)
            tk.Label(row, text=">=", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 11)).pack(side="left", padx=8)
            tk.Entry(row, textvariable=min_var, width=5, bg=UI_BG, fg=UI_TEXT, insertbackground=UI_TEXT,
                     relief="flat", font=("Segoe UI", 12), justify="center", highlightbackground=UI_BORDER,
                     highlightcolor=UI_ACCENT, highlightthickness=1).pack(side="left", ipady=5)
            entry["unit_label"] = tk.Label(row, text="%", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 11))
            entry["unit_label"].pack(side="left", padx=(4, 0))
            entry["stat_var"], entry["min_var"] = stat_var, min_var
            for var in (stat_var, min_var):
                var.trace_add("write", lambda *_: self._parse_target())
        elif kind == "combo":
            count_row = tk.Frame(body, bg=UI_SURFACE)
            count_row.pack(fill="x", pady=(0, 4))
            tk.Label(count_row, text="At least", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 10)).pack(side="left")
            count = str(data.get("count", 3))
            count_var = tk.StringVar(value=count if count in ("1", "2", "3") else "3")
            for n in ("1", "2", "3"):
                tk.Radiobutton(count_row, text=n, value=n, variable=count_var, bg=UI_SURFACE, fg=UI_TEXT,
                               selectcolor=UI_BG, activebackground=UI_SURFACE, activeforeground=UI_TEXT,
                               highlightthickness=0, font=("Segoe UI", 10, "bold")).pack(side="left", padx=(6, 0))
            tk.Label(count_row, text="of the 3 lines are one of:", fg=UI_MUTED, bg=UI_SURFACE,
                     font=("Segoe UI", 10)).pack(side="left", padx=(8, 0))
            count_var.trace_add("write", lambda *_: self._parse_target())
            grid = tk.Frame(body, bg=UI_SURFACE)
            grid.pack(fill="x")
            chosen = set(data.get("combo", []))
            combo_vars = {}
            columns = [stat_names[:5], stat_names[5:9],
                       ["Critical Damage", "Skill Cooldowns", "Item Drop Rate", "Mesos Obtained"]]
            for col, names in enumerate(columns):
                for r, nm in enumerate(names):
                    var = tk.BooleanVar(value=nm in chosen)
                    combo_vars[nm] = var
                    tk.Checkbutton(grid, text=nm, variable=var, bg=UI_SURFACE, fg=UI_TEXT, selectcolor=UI_BG,
                                   activebackground=UI_SURFACE, activeforeground=UI_TEXT, highlightthickness=0,
                                   font=("Segoe UI", 10), anchor="w").grid(row=r, column=col, sticky="w",
                                                                           padx=(0, 12), pady=1)
                    var.trace_add("write", lambda *_: self._parse_target())
            entry["count_var"], entry["combo_vars"] = count_var, combo_vars
        elif kind == "cp":
            tk.Label(body, text="Stops on any '+' in an AFTER card's Combat Power Change, like Flames.\n"
                                "Bright cube only.", fg=UI_MUTED, bg=UI_SURFACE, justify="left",
                     font=("Segoe UI", 10)).pack(anchor="w")
        else:
            tk.Label(body, text="Lines required:", fg=UI_MUTED, bg=UI_SURFACE,
                     font=("Segoe UI", 10)).pack(anchor="w", pady=(0, 4))
            rows_box = tk.Frame(body, bg=UI_SURFACE)
            rows_box.pack(fill="x")
            entry["perstat_rows"] = []

            def add_row(stat=None, count="1"):
                if len(entry["perstat_rows"]) >= 3:
                    return
                row = tk.Frame(rows_box, bg=UI_SURFACE)
                row.pack(fill="x", pady=2)
                taken = {v.get() for _r, v, _c in entry["perstat_rows"]}
                free = [n for n in stat_names if n not in taken]
                stat_var = tk.StringVar(value=stat if stat in stat_names else (free[0] if free else stat_names[0]))
                count_var = tk.StringVar(value=str(count) if str(count) in ("1", "2", "3") else "1")
                menu = ttk.OptionMenu(row, stat_var, stat_var.get(), *stat_names, style="Cubes.TMenubutton")
                menu.pack(side="left", fill="x", expand=True)
                menu["menu"].config(bg=UI_SURFACE, fg=UI_TEXT, activebackground=UI_BUTTON,
                                    activeforeground=UI_TEXT, font=("Segoe UI", 10), bd=0)
                tk.Label(row, text="x", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 11)).pack(side="left", padx=8)
                for n in ("1", "2", "3"):
                    tk.Radiobutton(row, text=n, value=n, variable=count_var, bg=UI_SURFACE, fg=UI_TEXT,
                                   selectcolor=UI_BG, activebackground=UI_SURFACE, activeforeground=UI_TEXT,
                                   highlightthickness=0, font=("Segoe UI", 10, "bold"), padx=3).pack(side="left")
                pair = (row, stat_var, count_var)
                entry["perstat_rows"].append(pair)
                if len(entry["perstat_rows"]) > 1:
                    OverlayApp._button(row, "x", lambda pr=pair: remove_row(pr), UI_BUTTON, UI_TEXT).pack(
                        side="left", padx=(10, 0))
                for var in (stat_var, count_var):
                    var.trace_add("write", lambda *_: self._parse_target())
                self._bind_wheel(row)
                if hasattr(self, "_target_label"):
                    self._parse_target()

            def remove_row(pair):
                entry["perstat_rows"].remove(pair)
                pair[0].destroy()
                if not entry["perstat_rows"]:
                    add_row()
                self._parse_target()
            entry["add_perstat_row"] = add_row
            add_button = OverlayApp._button(body, "+ Add a stat", add_row, UI_BUTTON, UI_TEXT)
            add_button.pack(anchor="w", pady=(6, 0))
            entry["add_perstat_button"] = add_button
            needs = data.get("needs") if isinstance(data.get("needs"), dict) else {}
            for nm, c in list(needs.items())[:3] or [(None, "1")]:
                add_row(nm, str(c))

    @staticmethod
    def _leg_value(v):
        return "3" if v is True else (str(v) if str(v) in ("0", "2", "3") else "0")

    def _leg_box(self, parent, var, **pack):
        """The any / 2+ / all 3 legendary picker for one goal."""
        box = tk.Frame(parent, bg=UI_SURFACE)
        box.pack(**pack)
        tk.Label(box, text="legendary:", fg=UI_MUTED, bg=UI_SURFACE, font=("Segoe UI", 9)).pack(side="left")
        for value, text in (("0", "any"), ("2", "2+"), ("3", "all 3")):
            tk.Radiobutton(box, text=text, value=value, variable=var, bg=UI_SURFACE, fg=UI_MUTED,
                           selectcolor=UI_BG, activebackground=UI_SURFACE, activeforeground=UI_TEXT,
                           highlightthickness=0, font=("Segoe UI", 9), padx=2).pack(side="left")
        var.trace_add("write", lambda *_: self._parse_target())

    def _goal_list(self):
        """Every goal as plain data, in order - what gets saved and preset."""
        out = []
        for entry in self._goal_rows:
            item = {"kind": entry["kind"], "legendary": entry["leg_var"].get(),
                    "join": entry["join_var"].get() if entry["join_var"] is not None else ""}
            if entry["kind"] == "total":
                item.update(stat=entry["stat_var"].get(), min=entry["min_var"].get().strip().rstrip("%"))
            elif entry["kind"] == "combo":
                item.update(count=int(entry["count_var"].get()),
                            combo=[n for n, v in entry["combo_vars"].items() if v.get()])
            elif entry["kind"] == "cp":
                pass                             # nothing to set: any increase
            else:
                needs = {}
                for _r, stat_var, count_var in entry["perstat_rows"]:
                    needs[stat_var.get()] = needs.get(stat_var.get(), 0) + int(count_var.get())
                item.update(needs=needs)
            out.append(item)
        return out


    def _reset_target(self):
        """Back to a single empty goal; the cube type stays."""
        self._apply_target({"cube_type": self._cube_var.get()})
        self._preset_var.set("(none)")
        self._set_status("Looking for reset.")

    def _load_preset(self, name):
        data = self._load_presets().get(name)
        if data is None:
            self._refresh_presets()
            return
        self._apply_target(data)
        self._preset_var.set(name)
        self._set_status(f"Preset '{name}' loaded.")

    def _save_preset(self):
        from tkinter import simpledialog
        current = self._preset_var.get()
        name = simpledialog.askstring("Save preset", "Preset name (e.g. the item):",
                                      initialvalue=current if not current.startswith("(") else "",
                                      parent=self.root)
        if not name or not name.strip():
            return
        name = name.strip()
        presets = self._load_presets()
        presets[name] = self._target_dict()
        self._store_presets(presets)
        self._preset_var.set(name)
        self._refresh_presets()
        self._set_status(f"Preset '{name}' saved.")

    def _delete_preset(self):
        name = self._preset_var.get()
        presets = self._load_presets()
        if name not in presets:
            self._set_status("Pick a preset to delete first.")
            return
        del presets[name]
        self._store_presets(presets)
        self._preset_var.set("")
        self._refresh_presets()
        self._set_status(f"Preset '{name}' deleted.")

    def _parse_target(self):
        """Build the goal list into one target. Each goal contributes its own
        object; they combine top to bottom with the OR / AND each goal carries,
        so 'A OR B AND C' is (A OR B) AND C."""
        global ALL_STATS_COUNTS
        ALL_STATS_COUNTS = bool(self._all_stats_var.get())
        goals, joins, problems = [], [], []
        for entry in self._goal_rows:
            kind, made = entry["kind"], None
            if kind == "total":
                name = entry["stat_var"].get()
                unit = next((u for n, _w, u in POTENTIAL_STATS if n == name), "%")
                entry["unit_label"].config(text=unit)
                # Cooldowns and MP cost are written with a minus in game ("-2 sec").
                # Type 2 or -2 - both mean the same thing, since totals are counted
                # by size, not by sign.
                raw = entry["min_var"].get().strip().rstrip("%").lstrip("+-").strip()
                if raw.isdigit() and int(raw) > 0:
                    made = TotalGoal(name, int(raw), unit)
                else:
                    problems.append("enter a minimum value for the total")
            elif kind == "combo":
                chosen = [n for n, v in entry["combo_vars"].items() if v.get()]
                if chosen:
                    made = ComboGoal(chosen, int(entry["count_var"].get()))
                else:
                    problems.append("tick the stats for the combination")
            elif kind == "cp":
                if self.profile.pick_label == "rightmost":
                    made = CPGoal()
                else:
                    problems.append("Combat Power increase needs the Bright cube (its Reset dialog shows the number)")
            else:
                needs = {}
                for _r, stat_var, count_var in entry["perstat_rows"]:
                    needs[stat_var.get()] = needs.get(stat_var.get(), 0) + int(count_var.get())
                entry["add_perstat_button"].config(
                    state="normal" if len(entry["perstat_rows"]) < 3 else "disabled")
                if not needs:
                    problems.append("add a stat and how many lines of it you need")
                elif sum(needs.values()) > 3:
                    problems.append(f"lines per stat needs {sum(needs.values())} lines - an item only has 3")
                else:
                    made = PerStatGoal(needs)
            if made is not None:
                need = entry["leg_var"].get()
                goals.append(LegendaryOnly(made, int(need)) if need in ("2", "3") else made)
                if len(goals) > 1 and entry["join_var"] is not None:
                    joins.append(entry["join_var"].get())
        if problems:
            self.target = None
            self._target_label.config(text="; ".join(problems).capitalize() + ".", fg=UI_PRIMARY)
        elif not goals:
            self.target = None
            self._target_label.config(text="Add a goal to cube for.", fg=UI_MUTED)
        else:
            self.target = goals[0] if len(goals) == 1 else CombinedGoal(goals, joins)
            self._target_label.config(text="Stop when: " + self.target.describe(), fg=UI_ACCENT)
        try:
            CUBES_TARGET_FILE.write_text(json.dumps({"goals": self._goal_list(),
                                                     "all_stats": ALL_STATS_COUNTS,
                                                     "item": self._item_var.get()}), encoding="utf-8")
        except Exception:
            pass

    def _start_selection(self):
        if self._selector is not None:
            return
        self.overlay.withdraw()
        self._set_status("Drag a box over the three Potential lines.")
        self._selector = RegionSelector(parent=self.root, on_done=self._finish_selection)

    def _finish_selection(self, region):
        self._selector = None
        if region is not None:
            self.region = tuple(int(v) for v in region)
            self.panels = [self.region]
            self.results = []
            self.cp_boxes = []
            self._layout_columns()
            self.label_box = None      # hand-placed: the cube-row check can't locate the row, so it stays off
            self._save_region()
            self._set_status(f"Box set: {self.region}")
        self._sync_overlay()

    def _auto_locate(self, near=None):
        """Find the panel(s) on screen. *near* = a saved box: search only a
        band of the screen around it first (a full-screen search is ~3 s, the
        band ~0.3 s) and fall back to the whole screen if nothing is there."""
        self._set_status("Auto-locate: scanning the screen...")
        self.results = []                # only a successful locate + read fills this
        self.root.update_idletasks()
        self.overlay.withdraw()
        try:
            with mss.MSS() as sct:
                desktop, in_game = search_area(sct)  # only the game window: a stream shows the same dialog
                shot = sct.grab(desktop)
            full_gray = np.array(Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX").convert("L"))
            want =4 if self.profile.pick_label == "rightmost" else 1
            peaks = []
            if near:
                # Full width (Reset x1 / x3 lay the cards out differently) but only
                # the rows around the saved box: the dialog itself does not move.
                pad = near[3]
                y0 = max(0, near[1] - desktop["top"] - pad)
                y1 = min(full_gray.shape[0], near[1] - desktop["top"] + near[3] + pad)
                best, peaks, shape = locate_label(full_gray[y0:y1], self.profile.label_gray(), max_peaks=want)
                peaks = [(x, y + y0) for x, y in peaks]
            if not peaks:
                best, peaks, shape = locate_label(full_gray, self.profile.label_gray(), max_peaks=want)
        except Exception as error:
            self._set_status(f"Auto-locate failed: {error}")
            self._sync_overlay()
            return
        if not peaks:
            self._set_status(f"Auto-locate: Potential panel not found (best match {best:.2f}).")
            self._sync_overlay()
            try:        # keep what the screen looked like, for support
                DEBUG_CAPTURE_DIR.mkdir(exist_ok=True)
                Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX").save(
                    DEBUG_CAPTURE_DIR / "cubes_autolocate_fail.png")
            except Exception:
                pass
            return
        sh, sw = shape
        if self.profile.pick_label == "rightmost":
            # Reset dialog: BEFORE is the leftmost label; every other one is an AFTER
            # card (1 on Reset x1, 3 on Reset x3). All of them get read each roll.
            found = sorted(peaks)
            if len(found) >= 2:
                # The card the cursor is on is highlighted and its label scores too low
                # to match, so fill the gaps: cards are evenly spaced, so walk from the
                # leftmost label in steps of the smallest gap seen.
                step = min(b[0] - a[0] for a, b in zip(found, found[1:]))
                count = round((found[-1][0] - found[0][0]) / step) + 1
                found = [(found[0][0] + k * step, found[0][1]) for k in range(count)]
            afters = found[1:] or found
        else:
            afters = peaks[:1]
        x, y = afters[-1]
        self.label_box = (desktop["left"] + x, desktop["top"] + y, sw, sh)
        self.panels = [tuple(self.profile.block_for((desktop["left"] + px, desktop["top"] + py), (sh, sw)))
                       for px, py in afters]
        self.region = self._union(self.panels)
        self.results = []
        # Bright's label IS "Combat Power Change": the number sits right under it,
        # the same field Flames reads. The Glowing panel's label is "Potential".
        self.cp_boxes = ([cp_number_box(desktop["left"] + px, desktop["top"] + py, sw, sh) for px, py in afters]
                         if self.profile.pick_label == "rightmost" else [])
        self.count_box = None
        if self.profile.cubes_left == "count":
            try:
                # The Remaining pill sits below the cards: search from the cards down.
                ry0 = max(0, self.region[1] - desktop["top"])
                rbest, rpeaks, (rh, rw) = locate_label(full_gray[ry0:], self._remaining_gray(), max_peaks=1)
                if rpeaks:
                    rx, ry = rpeaks[0]
                    ry += ry0
                    dx, dy, w, h = REMAINING_COUNT_BOX
                    self.count_box = (desktop["left"] + rx + round(dx * rw), desktop["top"] + ry + round(dy * rh),
                                      round(w * rw), round(h * rh))
            except Exception:
                pass
        self._save_region()
        self._sync_overlay()
        try:        # what F7 saw: the labels it matched and the boxes it derived (for support)
            dbg = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            draw = ImageDraw.Draw(dbg)
            for px, py in peaks:
                draw.rectangle((px, py, px + sw, py + sh), outline="yellow", width=2)
            for px, py, pw, ph in self.panels + ([self.count_box] if self.count_box else []):
                draw.rectangle((px - desktop["left"], py - desktop["top"], px - desktop["left"] + pw,
                                py - desktop["top"] + ph), outline="red", width=2)
            DEBUG_CAPTURE_DIR.mkdir(exist_ok=True)
            dbg.save(DEBUG_CAPTURE_DIR / "cubes_autolocate.png", compress_level=1)   # 80 ms, not 250
        except Exception:
            pass
        where = "in the MapleStory window" if in_game else "on screen (MapleStory window not found)"
        self._set_status(f"Found {len(self.panels)} Potential panel(s) {where} (match {best:.2f}). Press F9 to read.")
        self._read()

    _remaining_cache = None

    @classmethod
    def _remaining_gray(cls):
        if cls._remaining_cache is None:
            cls._remaining_cache = np.array(Image.open(REMAINING_LABEL_PATH).convert("L"))
        return cls._remaining_cache

    @staticmethod
    def _union(boxes):
        x1 = min(b[0] for b in boxes)
        y1 = min(b[1] for b in boxes)
        x2 = max(b[0] + b[2] for b in boxes)
        y2 = max(b[1] + b[3] for b in boxes)
        return (x1, y1, x2 - x1, y2 - y1)

    def _read_cps(self):
        """Each AFTER card's Combat Power Change: '+<number>' or None (negative,
        zero, or unreadable), through the exact Flames reader. A '+' only counts
        when a second, fresh grab says '+' too - Flames' confirm read, since a
        stray OCR frame stopping a run would cost the roll. [] without boxes."""
        def once():
            return [read_delta_from_image(_grab(box), save_debug=False) for box in self.cp_boxes]
        cps = once()
        if any(cps):
            again = once()
            cps = [a if a and b else None for a, b in zip(cps, again)]
        return cps

    def _read_panels(self, img):
        """Read every panel out of one grab of the union box: each card's
        three lines are OCR'd and totalled on their own. Returns a list of
        (tiers, lines), one per panel, left to right."""
        ox, oy = self.region[0], self.region[1]

        def read(box):
            px, py, pw, ph = box
            crop = img.crop((px - ox, py - oy, px - ox + pw, py - oy + ph))
            try:
                tiers = read_potential_tiers(crop, self.profile)
                geometry = f"{self.profile.name.lower()}:{crop.width}x{crop.height}"
                known = self._templates.setdefault(geometry, {})
                bands = [line_band_key(crop, self.profile, i) for i in range(3)]
                keys = [key for key, _band in bands if key]
                # Every line already recognised: no OCR at all, and a match is a
                # lookup rather than a reading, so it cannot come out wrong. A
                # line the current key misses is tried again under the old one,
                # which is how the table reads what older builds learned.
                found = []
                for key, band in bands:
                    if not key:
                        continue
                    pair = known.get(key)
                    if pair is None and band is not None:
                        pair = known.get(line_band_legacy_key(band))
                    found.append(pair)
                if found and all(pair is not None for pair in found):
                    self._cache_hits += 1
                    return tiers, found
                lines = _drop_impossible(read_potential_lines(crop, self.profile), tiers)
                self._cache_misses += 1
                self._learn_lines(known, keys, lines)
                return tiers, lines
            except Exception:
                return [None] * 3, []
        # A read that misses the cache is its own Tesseract process (~150 ms):
        # three cards in parallel take one read's time, not three.
        return list(_OCR_POOL.map(read, self.panels or [self.region]))

    def _learn_lines(self, known, keys, lines):
        """Learn from this reading, line by line. A line only joins the table
        once TWO separate reads of the same picture have said the same thing -
        a wrong template would be believed for ever, and one read is not enough
        to be sure. Lines beside a garbled one are still learned: the garbling
        is per line, and every line is checked against the names and values the
        game can actually produce."""
        if not lines or len(lines) != len(keys):
            return
        for key, (stat, value) in zip(keys, lines):
            if key in known:
                continue
            if str(stat).startswith("?? ") or stat not in KNOWN_LINE_NAMES:
                continue                     # a doubtful line teaches nothing
            if value is not None and not (_value_fits_tier(stat, "unique", value)
                                          or _value_fits_tier(stat, "legendary", value)):
                continue
            if self._pending.get(key) == (stat, value):
                known[key] = (stat, value)   # seen the same thing twice: trust it
                self._pending.pop(key, None)
                self._new_templates += 1
            else:
                self._pending[key] = (stat, value)
        if self._new_templates >= CUBES_TEMPLATE_SAVE_EVERY:
            self._save_templates()

    def _save_templates(self):
        """Write what this machine has learned, so a restart keeps it."""
        self._new_templates = 0
        try:
            data = {"version": 1, "lines": {g: {k: list(v) for k, v in e.items()}
                                            for g, e in self._templates.items() if e}}
            LINE_TEMPLATES_FILE.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            pass

    # ---- read --------------------------------------------------------------
    def _read(self):
        """One read from the UI thread (F7 / the button)."""
        if not self.region:
            self._set_status("No box yet - press F7 or F8 first.")
            return
        # Hide the box while grabbing so its own border is not in the crop (the
        # Flames smudge lesson), then bring it back.
        self.overlay.withdraw()
        self.root.update_idletasks()
        try:
            img = _grab(self.region)
            results = self._read_panels(img)
            self.results = results
            self.cps = self._read_cps()
            self._shown_panel = next((i for i, (t, l) in enumerate(results)
                                      if self.target is not None and self.target.check(l, t, self._cp(i))), 0)
            self.tiers, self.lines = results[self._shown_panel]
        except Exception as error:
            self._set_status(f"Read failed: {error}")
            self.tiers, self.lines = [None] * 3, []
        finally:
            self._sync_overlay()
        self._show_lines()

    def _cp(self, i, cps=None):
        """Card *i*'s Combat Power read, or None when there isn't one."""
        cps = self.cps if cps is None else cps
        return cps[i] if i < len(cps) else None

    def _layout_columns(self):
        """Show one column per panel: a single card gets the full width and
        the big font; three cards sit side by side in a smaller font."""
        n = max(1, min(3, len(self.panels)))
        multi = n > 1
        wrap = (APP_WIDTH - 100) // 3 if multi else APP_WIDTH - 90   # equal thirds of the card, or the full width
        for k, col in enumerate(self._cols):
            col["frame"].grid_forget()
            # a weight-0 column inside a uniform group squeezes the others to nothing,
            # so hidden columns leave the group
            self._cols_frame.columnconfigure(k, weight=1 if k < n else 0, uniform="after" if k < n else "")
            if k < n:
                col["frame"].grid(row=0, column=k, sticky="nsew", padx=(0, 10 if k < n - 1 else 0))
            col["head"].pack_forget()
            if multi:
                col["head"].pack(fill="x", pady=(0, 2), before=col["lines"][0].master)
            for lbl in col["lines"]:
                lbl.config(font=("Segoe UI", 10 if multi else 13, "bold"), wraplength=wrap - 20)
            col["total"].config(font=("Segoe UI", 10 if multi else 12, "bold"), wraplength=wrap)

    def _show_lines(self):
        self._layout_columns()
        results = self.results or [(self.tiers, self.lines)]
        good_total = 0
        for k, col in enumerate(self._cols[:max(1, len(self.panels))]):
            tiers, lines = results[k] if k < len(results) else ([None] * 3, [])
            for lbl, (dot, dot_id), entry, tier in zip(col["lines"], col["dots"], lines + [None] * 3, tiers + [None] * 3):
                colour = POTENTIAL_TIER_COLOURS.get(tier)
                dot.itemconfig(dot_id, fill=colour or UI_SURFACE, outline=colour or UI_BORDER)
                if entry is None:
                    lbl.config(text="-", fg=UI_MUTED)
                elif entry[1] is None:
                    lbl.config(text=f"? {entry[0]}", fg=UI_MUTED)
                else:
                    lbl.config(text=f"{entry[0]}  {entry[1]}", fg=UI_TEXT)
            good = [e for e in lines if e[1] is not None]
            good_total += len(good)
            totals = total_potential_lines(good)
            text = "\n".join(f"{stat}  {value}" for stat, value in totals) if totals else "-"
            cp = self._cp(k)
            if self.cp_boxes:
                text += f"\nCP {cp}" if cp else "\nCP no increase"
            matched = self.target is not None and good and self.target.check(lines, tiers, cp)
            rows = _progress_rows(self.target, lines, tiers, cp) if (self.target is not None and good) else []
            self._show_steps(col, rows)
            col["total"].config(text=text, fg=UI_ACCENT if matched else UI_TEXT)
            col["head"].config(fg=UI_ACCENT if matched else UI_MUTED)
        which = f" (AFTER #{self._shown_panel + 1} of {len(self.panels)})" if len(self.panels) > 1 else ""
        self._set_status(f"Read {good_total} line(s){which}." if good_total else "Nothing readable in the box.")

    def _show_steps(self, col, rows):
        """One line per goal under the total, the met one in the accent colour."""
        labels = col["step_labels"]
        wrap = col["total"].cget("wraplength") or 0
        while len(labels) < len(rows):
            lbl = tk.Label(col["steps"], text="", fg=UI_MUTED, bg=UI_SURFACE, anchor="w",
                           justify="left", font=("Segoe UI", 9), wraplength=wrap)
            lbl.pack(fill="x")
            labels.append(lbl)
        for lbl, (text, met) in zip(labels, rows):
            lbl.config(text="\u2192 " + text, fg=UI_ACCENT if met else UI_MUTED,
                       font=("Segoe UI", 9, "bold") if met else ("Segoe UI", 9), wraplength=wrap)
            lbl.pack(fill="x")
        for lbl in labels[len(rows):]:
            lbl.pack_forget()

    # ---- cube loop -------------------------------------------------------------
    def _toggle_beep(self):
        if self._audio is not None:
            self._audio.set_muted(not self._audio.muted)
            self.beep_enabled = not self._audio.muted
        else:
            self.beep_enabled = not self.beep_enabled
        self._set_status("Audio muted." if not self.beep_enabled else "Audio on.")

    def _toggle_loop(self):
        if self.looping:
            self._stop_loop("Stopped.")
            return
        if not self.region:
            self._set_status("No box yet - press F7 or F8 first.")
            return
        if self.target is None:
            self._set_status("Set what you are looking for first.")
            return
        if self.root.focus_displayof() is not None:
            self._set_status("Focus the game, then press F9.")
            return
        if self.profile.pick_label == "rightmost" and self.label_box:
            # Bright: the boxes came from F7, and Reset x1 / x3 lay the cards out
            # differently - re-locate on every start so a dialog switch can't
            # leave stale boxes (the loop would then read the wrong place).
            self._auto_locate(near=self.region)
            if not self.results:
                return                       # auto-locate said what went wrong
        if _uses_cp(self.target) and not self.cp_boxes:
            self._set_status("The Combat Power goal needs the Bright Reset dialog found - press F7 on it first.")
            return
        self.looping = True
        self.rolls = 0
        self._loop_button.config(text="Stop (F9)")
        if self.discord is not None and self.discord.enabled and self._discord_modes()["cubes"]:
            own = []
            for w in (self.root, self.overlay):
                try:
                    own.append(w.winfo_id())
                except (AttributeError, tk.TclError):
                    pass
            self._activation_target = bind_foreground_target(self.region, own, report=self._set_status)
        self.overlay.withdraw()          # the box must not be in the crops the loop takes
        self.root.update_idletasks()     # ...so make sure it is actually gone before the first grab
        self._mouse.lock()
        self._log_run_details()
        self._loop_thread = threading.Thread(target=self._cube_loop, daemon=True, name="cube-loop")
        self._loop_thread.start()
        self._set_status(f"Cubing until {self._describe(self.target)} ...")

    def _log_run_details(self):
        """Everything needed to make sense of the rolls that follow."""
        boxes = " ".join("[%d,%d %dx%d]" % tuple(int(v) for v in b) for b in (self.panels or [self.region]))
        # The date, because every other line carries only a clock: a log read
        # weeks later cannot otherwise tell which day a session belongs to, and
        # the incremental statistics in tools/cube_stats.py key sessions by it.
        self._log(f"--- Start: {APP_VERSION}, {self.profile.name} cube, "
                  f"{len(self.panels or [1])} card(s), {time.strftime('%Y-%m-%d')}")
        self._log(f"    box {tuple(int(v) for v in self.region)}  cards {boxes}"
                  f"  count box {tuple(int(v) for v in self.count_box) if self.count_box else 'none'}")
        self._log(f"    item: {self._item_var.get()}")
        self._log(f"    goal: {self._describe(self.target)}")
        self._log(f"    All Stats counts as base stats: {bool(self._all_stats_var.get())}"
                  f"  |  needs {_min_legendary(self.target)} legendary line(s)")

    def _stop_loop(self, message):
        self.looping = False
        self._mouse.unlock()
        self._loop_button.config(text="Start (F9)")
        self._sync_overlay()
        self._set_status(message)

    def _press_sequence(self):
        """One cube: left click, then this cube type's Enters, with a small
        jittered gap."""
        pydirectinput.click()
        self._mouse.reassert()
        for _ in range(self.profile.enters):
            time.sleep(OverlayApp._jittered(CUBES_PRESS_GAP))
            if not self.looping:
                return
            pydirectinput.press("enter")

    def _cube_loop(self):
        """Wrapper so a crash in the watch thread is reported instead of leaving
        the app sitting there looking busy."""
        try:
            self._cube_loop_body()
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            self._requests.put(lambda detail=detail: self._stop_loop(
                f"Stopped after {self.rolls} roll(s): the run hit an internal error ({detail}). "
                f"Nothing was pressed after it."))

    def _cube_loop_body(self):
        """Watch thread. Read the current lines first (an item that already
        matches is never rolled away). Then: spam on, poll the box until its
        pixels change (the panel redrew with a new roll), spam OFF, OCR the
        new lines, check the total; on a miss, spam on again. Everything
        UI-facing goes back to the Tk thread through the request queue."""
        target = self.target
        need_legendary = _min_legendary(target)
        needs_cp = _uses_cp(target)
        time.sleep(0.1)                  # let the overlay's hide land on screen before the first grab
        img = _grab(self.region)
        first = True
        self._left_guess, self._left_since = None, 0   # Remaining count, tracked between reads
        self._count_warned = False                    # ...and whether this run already said it can't read it
        self._redraws = []               # recent redraw times; the re-press wait is learned from them
        self._press_delay = 0.0          # ...and the pause before the first press, from whether it lands
        self._press_streak = 0           # clean presses in a row, before the pause is shaved again
        self._last_ink = None            # card text of the last counted roll, to spot a repeat
        self._ink_diff = 1.0             # how different this roll's text was - logged, to tune the cut
        self._repeats = 0                # presses the game refused, seen as the same panel coming back
        self._last_roll_at = time.perf_counter()   # ...and when one last got through, so a run that
                                                   # only refuses can be ended (CUBES_STUCK_SECONDS)
        while self.looping and self._running:
            if not first:
                # The highlight on the selected slot pulses: a single sample can
                # catch it dim and read as "no cube selected" while the stack is
                # still full. Only a reading that survives a second look stops a
                # run. Costs nothing on a normal roll - it runs only when the
                # first check already said empty.
                empty = not self._cubes_left_cached()
                if empty:
                    time.sleep(CUBES_EMPTY_CONFIRM)
                    empty = not self._cubes_left_cached()
                if empty:
                    n = max(1, len(self.panels))
                    why = (f"fewer than the {n} cubes a Reset x{n} needs" if n > 1
                           else "no cubes left (no cube selected in the material row)")
                    self._requests.put(lambda why=why: self._stop_loop(f"Stopped after {self.rolls} roll(s): {why}."))
                    return
                if not self._has_text(img):
                    # Caught the panel mid-blink; get a real frame to compare against.
                    img = self._settle(img)
                before = np.asarray(img.convert("L"), dtype=np.int16)
                img = None
                # A single missed press must not end a run: if the panel doesn't change,
                # send the sequence again before giving up. (Seen in play: stopped with
                # cubes left and the dialog open - one dropped input.)
                t0 = time.perf_counter()
                repressed = 0
                for attempt in range(1 + CUBES_SEQUENCE_RETRIES):
                    if attempt:
                        repressed = attempt
                        self._requests.put(lambda a=attempt: self._set_status(
                            f"No change in {self._change_wait() * attempt:.2f}s - pressing again "
                            f"({a}/{CUBES_SEQUENCE_RETRIES}). A dropped press, or the game was slow "
                            f"(then this spends another cube)."))
                    if not attempt and self._press_delay:
                        time.sleep(self._press_delay)      # only the first; retries already wait
                    self._press_sequence()
                    t1 = time.perf_counter()
                    # Each retry waits longer than the last. After a roll the game
                    # refuses the next press for about 1.2s (measured at 60fps), and
                    # on a fast client the learned wait is short enough that all three
                    # presses could land inside that window - the panel never changes
                    # and a run with cubes left stops for nothing.
                    deadline = time.perf_counter() + self._change_wait() * (1 + attempt)
                    while self.looping and self._running and time.perf_counter() < deadline:
                        time.sleep(CUBES_CHANGE_POLL)
                        cur_img = _grab(self.region)
                        cur = np.asarray(cur_img.convert("L"), dtype=np.int16)
                        if cur.shape == before.shape and (np.abs(cur - before) > 40).mean() >= CUBES_CHANGE_FRAC:
                            img = cur_img
                            break
                    if self.profile.learn_press_delay:
                        # Landed first time: creep the pause back down, so it never
                        # sits high once the game stops needing it. Refused: add more
                        # than we shave, so it climbs quickly to whatever works now.
                        if img is not None and not attempt:
                            self._press_streak += 1
                            if self._press_streak >= CUBES_PRESS_DELAY_STREAK:
                                self._press_delay = max(0.0, self._press_delay - CUBES_PRESS_DELAY_DOWN)
                                self._press_streak = 0
                        elif img is None:
                            self._press_delay = min(CUBES_PRESS_DELAY_MAX,
                                                    self._press_delay + CUBES_PRESS_DELAY_UP)
                            self._press_streak = 0
                    if img is not None or not self.looping:
                        break
                if not self.looping:
                    break
                if img is None:
                    self._requests.put(lambda: self._stop_loop(
                        f"Stopped after {self.rolls} roll(s): the panel did not change after "
                        f"{1 + CUBES_SEQUENCE_RETRIES} tries (out of cubes, or the dialog closed?)."))
                    return
                # The redraw may still be animating on the first differing frame -
                # wait for the pixels to hold still before trusting the OCR, but
                # start reading that frame now: on a panel that was already still
                # the read is done by the time the wait is over.
                t2 = time.perf_counter()
                self._redraws.append(t2 - t1)        # what this game/PC really takes to redraw
                del self._redraws[:-20]
                # A goal that needs legendary lines can be ruled out from the icon
                # colours alone (0.6 ms), so don't pay for a read that cannot match.
                skip = bool(need_legendary) and not self._tiers_could_match(img, need_legendary)[0]
                early = (None if skip or not self._has_text(img)
                         else _OCR_POOL.submit(self._read_panels, img))
                settled = self._settle(img)
                if early is not None and self._same_frame(img, settled):
                    results = early.result()          # the frame never moved - that read stands
                else:
                    results = None
                img = settled
                # The very same panel again. The game refuses a press for about
                # 1.2s after a roll (measured at 60fps) and then finishes the
                # old animation, which looks like a change: without this check
                # one cube is counted, read and displayed twice. Nearly half of
                # every Bright run was these.
                ink = self._cards_ink(img)
                self._ink_diff = (1.0 if self._last_ink is None or self._last_ink.shape != ink.shape
                                  else float((self._last_ink != ink).mean()))
                if self._ink_diff < CUBES_SAME_ROLL_INK:
                    if self.profile.learn_press_delay:
                        self._press_delay = min(CUBES_PRESS_DELAY_MAX,
                                                self._press_delay + CUBES_PRESS_DELAY_UP)
                        self._press_streak = 0
                    self._repeats += 1
                    # Every one of these restarts the re-press count above, so on
                    # its own it is an unbounded press loop - out of cubes (or
                    # fewer than a Reset xN needs) looks exactly like this.
                    if self._stuck_too_long():
                        n = max(1, len(self.panels))
                        why = (f"out of cubes for a Reset x{n}, or the game stopped taking the press"
                               if n > 1 else "out of cubes, or the game stopped taking the press")
                        self._requests.put(lambda why=why: self._stop_loop(
                            f"Stopped after {self.rolls} roll(s): the same panel came back for "
                            f"{CUBES_STUCK_SECONDS}s ({why})."))
                        return
                    continue
                self._last_ink = ink
                skipped_tiers = None
                if skip:
                    could, skipped_tiers = self._tiers_could_match(img, need_legendary)
                    if not could:
                        results = "skip"              # no read at all: the tiers cannot satisfy the goal
                t3 = time.perf_counter()
                self.rolls += 1
                self._last_roll_at = t3
            else:
                results = None
            first = False
            if results == "skip":
                self._requests.put(lambda t=skipped_tiers, r=self.rolls: self._show_skipped(t, r))
                continue
            if results is None:
                results = self._read_panels(img)
            if self.rolls:
                # Where the time of one roll went - the log shows it, so a slow
                # run says which stage (press / redraw / settle / read) is slow.
                t4 = time.perf_counter()
                # t1 is the end of the LAST press attempt, so on a re-press the
                # gap to t0 holds the failed attempt and its wait - say so.
                extra = f" (+{repressed} re-press)" if repressed else ""
                waited = f", wait {self._press_delay:.2f}" if self._press_delay else ""
                waited += f", {self._repeats} refused" if self._repeats else ""
                waited += f", ink {self._ink_diff:.3f}"
                timing = (f"{t4 - t0:.1f}s: press {t1 - t0:.2f}{extra}, redraw {t2 - t1:.2f}, "
                          f"settle {t3 - t2:.2f}, read {t4 - t3:.2f}"
                          f", known {100 * self._cache_hits // max(1, self._cache_hits + self._cache_misses)}%"
                          f" of {sum(len(e) for e in self._templates.values())}{waited}")
            else:
                timing = ""
            # Read on the settled frame, after the lines: the number redraws with the card.
            cps = self._read_cps() if needs_cp else []
            hit, which = None, 0
            for i, (tiers, lines) in enumerate(results):     # each card judged on its own 3 lines
                found = target.check(lines, tiers, self._cp(i, cps))
                if found:
                    hit, which = (found, ""), i
                    break
            tiers, lines = results[which]
            self._shown_panel = which
            self._requests.put(lambda tiers=tiers, lines=lines, results=results, cps=cps: (
                setattr(self, "tiers", tiers), setattr(self, "lines", lines),
                setattr(self, "results", results), setattr(self, "cps", cps), self._show_lines()))
            if hit is not None:
                # Log the card BEFORE the hit handler. Every losing roll records
                # its lines below, but a hit returns early, so the one roll worth
                # keeping was the one roll never written down - the 2026-10-20
                # hit survives only in its Discord ping. Same formatter, so it
                # reads like every other card line.
                self._requests.put(lambda cards=self._describe_cards(results): self._log("    " + cards))
                self._requests.put(lambda hit=hit: self._on_hit(hit))
                return
            self._requests.put(lambda timing=timing: self._set_status(
                f"Roll {self.rolls}: no match yet ({timing})." if self.rolls else "Current item doesn't match - cubing..."))
            if self.rolls:      # what every card said, so a bad read can be seen afterwards
                self._requests.put(lambda cards=self._describe_cards(results): self._log("    " + cards))
                if self._unsure(results):
                    name = self._snap(img, "unsure")
                    if name:
                        self._requests.put(lambda n=name: self._log(f"    saved {n} (a line was doubtful)"))

    def _change_wait(self):
        """How long to wait for the panel to change before assuming the press
        was dropped. Learned from this run's redraws (x3 for safety) instead of
        a flat second, so a dropped press is re-sent sooner on a fast client."""
        if not self._redraws:            # nothing measured yet - only the first roll
            return CUBES_CHANGE_TIMEOUT
        slowest = sorted(self._redraws)[-2 if len(self._redraws) > 4 else -1]   # ignore one freak outlier
        return max(CUBES_CHANGE_MIN_WAIT, min(CUBES_CHANGE_TIMEOUT, slowest * CUBES_CHANGE_SAFETY))

    def _snap(self, img, tag):
        """Save the panel as a small greyscale PNG, for looking at later. Best
        effort only - a failure here must never disturb a run."""
        now = time.perf_counter()
        last = getattr(self, "_last_snap", {})
        if tag in ("unsure", "partial") and now - last.get(tag, 0.0) < CUBES_SNAP_COOLDOWN:
            return None
        last[tag] = now
        self._last_snap = last
        try:
            DEBUG_CAPTURE_DIR.mkdir(exist_ok=True)
            # The tiers go in the name too (l/u/e/r per line, "-" for none), so a
            # folder listing already says what each roll was without opening it.
            marks = []
            ox, oy = self.region[0], self.region[1]
            for px, py, pw, ph in (self.panels or [self.region]):
                try:
                    crop = img.crop((px - ox, py - oy, px - ox + pw, py - oy + ph))
                    marks.append("".join((t or "-")[0] for t in read_potential_tiers(crop, self.profile)[:3]))
                except Exception:
                    marks.append("???")
            name = (f"cubes_{tag}_{time.strftime('%Y%m%d_%H%M%S_')}{int(now * 1000) % 1000:03d}"
                    f"_{'-'.join(marks)}.png")
            # Colour, not greyscale: the tier of each line is only in the icon
            # colour, and a picture without it can't say what the roll really was.
            img.convert("RGB").save(DEBUG_CAPTURE_DIR / name, optimize=True)
            self._snap_context(name)
            # Pruned per kind: a long run of doubtful reads must not evict the hits.
            kept = [f for f in sorted(DEBUG_CAPTURE_DIR.glob(f"cubes_{tag}_*.png"),
                                      key=lambda f: f.stat().st_mtime)
                    if not f.name.endswith("_game.png")]
            for f in kept[:-CUBES_SNAP_KEEP]:
                f.unlink(missing_ok=True)
                f.with_name(f.name.replace(".png", "_game.png")).unlink(missing_ok=True)
            return name
        except Exception:
            return None

    def _snap_context(self, name):
        """The screen around the box, so the picture the app read can be checked
        against what the game was showing at that moment. Half scale - it is for
        reading with your eyes, not for OCR."""
        try:
            pad = CUBES_SNAP_CONTEXT_PAD
            left, top, width, height = (int(v) for v in self.region)
            shot = _grab((left - pad, top - pad, width + 2 * pad, height + 2 * pad))
            small = shot.resize((max(1, shot.width // CUBES_SNAP_CONTEXT_SCALE),
                                 max(1, shot.height // CUBES_SNAP_CONTEXT_SCALE)))
            small.save(DEBUG_CAPTURE_DIR / name.replace(".png", "_game.png"), optimize=True)
        except Exception:
            pass                         # never let a picture disturb a run

    @staticmethod
    def _unsure(results):
        """Did anything about this read look doubtful? A line the gates threw
        out, a card that came back empty, or fewer lines than the tier icons say
        are there. A line with no number is NOT doubtful on its own - the game
        has plenty of those."""
        for _tiers, lines in results:
            if not lines or any(str(s).startswith("?? ") for s, _v in lines):
                return True
        return CubesApp._looks_partial(results)

    @staticmethod
    def _describe_cards(results):
        """One line holding every card's reading - lines, tiers and totals."""
        out = []
        for i, (tiers, lines) in enumerate(results, 1):
            shown = ", ".join(f"{st} {v}" if v else f"{st}?" for st, v in lines[:3]) or "nothing read"
            marks = "".join((t or "-")[0] for t in tiers[:3])
            out.append(f"#{i} [{marks}] {shown}")
        return " | ".join(out)

    @staticmethod
    def _looks_partial(results):
        """A card showing more tier icons than it has lines was caught mid-draw -
        the icons appear before the text finishes. Counted on lines PRESENT, not
        lines with a number: plenty of real lines carry no number at all
        ("HP Recovery Items and Skills.."), and they are not a broken read."""
        for tiers, lines in results:
            if sum(1 for t in tiers[:3] if t) > len(lines[:3]):
                return True
        return False

    @staticmethod
    def _ink(img):
        """The text pixels of a grab - the same mask the OCR is given. Glows and
        sparkles behind the panel barely touch it, but text fading in changes it
        on every frame, which is exactly the difference that matters here."""
        hsv = np.array(img.convert("HSV")).astype(int)
        return (hsv[..., 2] > OCR_MASK_VALUE_MIN) & (hsv[..., 1] < OCR_MASK_SATURATION_MAX)

    def _tiers_could_match(self, img, need):
        """Could any panel in this grab have *need* legendary lines? Read from
        the icon colours only - no OCR.

        Returns (could_match, the tiers of each panel). The tiers come back so
        that a roll skipped on this answer can still show something: without
        them the display keeps the last read's text and the run looks stuck."""
        ox, oy = self.region[0], self.region[1]
        seen = []
        for px, py, pw, ph in (self.panels or [self.region]):
            crop = img.crop((px - ox, py - oy, px - ox + pw, py - oy + ph))
            try:
                seen.append(read_potential_tiers(crop, self.profile)[:3])
            except Exception:
                return True, seen                 # can't tell - never skip on a guess
        return any(sum(1 for t in p if t == "legendary") >= need for p in seen), seen

    def _show_skipped(self, tiers, roll):
        """A roll the icons already ruled out: no read happened, so show the
        icons on their own. Leaving the previous roll's text up instead is what
        makes a long skipping run look like the app has stopped working."""
        self.results = [(p, []) for p in tiers]
        self.cps = []
        self.tiers = tiers[0] if tiers else [None] * 3
        self.lines = []
        self._shown_panel = 0
        self._show_lines()
        self._set_status(f"Roll {roll}: not enough legendary lines - skipped the read.")

    def _stuck_too_long(self):
        """Has this run gone CUBES_STUCK_SECONDS without a roll it could count?

        Only the refused-press path asks. Out of cubes - or fewer than a Reset
        xN needs - looks exactly like a very slow game from inside the loop:
        the press goes out, the same panel comes back. The difference is that a
        slow game eventually rolls, and an empty one never does."""
        return time.perf_counter() - self._last_roll_at > CUBES_STUCK_SECONDS

    def _cubes_left_cached(self):
        """Is there another cube to spend? The Remaining count costs a Tesseract
        spawn, so read it only every CUBES_COUNT_EVERY rolls (or once the running
        guess gets close to empty) and track it in between."""
        if self.profile.cubes_left != "count" or not self.count_box:
            return self._cubes_left()
        per_roll = max(1, len(self.panels))
        guess, since = self._left_guess, getattr(self, "_left_since", 0)
        # Trust the running guess only while it was counted recently AND there is
        # comfortably more than one press left; near empty, count every roll.
        if guess is not None and since < CUBES_COUNT_EVERY and guess - per_roll >= per_roll:
            self._left_guess, self._left_since = guess - per_roll, since + 1
            return True
        count = self._remaining_count()
        self._left_guess, self._left_since = count, 0
        if count is None and not getattr(self, "_count_warned", False):
            # An unreadable count is treated as "carry on", which is right (a
            # missed digit must not end a good run) but silent - and silent is
            # how a misplaced count box turns into a run that never stops on
            # its own. Say it once, so the log explains the next such run.
            self._count_warned = True
            self._requests.put(lambda: self._set_status(
                "Can't read the Remaining count - the run will not stop on it. "
                "Re-pick the count box if this keeps up."))
        return count is None or count >= per_roll

    def _remaining_count(self):
        """The Remaining pill as a number, or None when it can't be read."""
        try:
            img = _grab(self.count_box)
            big = img.resize((img.width * 4, img.height * 4), Image.LANCZOS)
            txt = pytesseract.image_to_string(
                big, config="--psm 7 -c tessedit_char_whitelist=0123456789").strip()
        except Exception:
            return None
        return int(txt) if txt.isdigit() else None

    @staticmethod
    def _same_frame(a, b):
        """Two grabs of the same box with no pixels moved between them."""
        x = np.asarray(a.convert("L"), dtype=np.int16)
        y = np.asarray(b.convert("L"), dtype=np.int16)
        return x.shape == y.shape and (np.abs(x - y) > 40).mean() < CUBES_CHANGE_FRAC

    def _cards_ink(self, img):
        """The text mask of the cards only. One grab covers all of them, and the
        gaps in between hold moving game background - judging 'has the panel
        finished drawing?' on that noise is what let reads land mid-draw."""
        if len(self.panels) < 2:
            return self._ink(img)
        ox, oy = self.region[0], self.region[1]
        parts = [self._ink(img.crop((px - ox, py - oy, px - ox + pw, py - oy + ph)))
                 for px, py, pw, ph in self.panels]
        width = min(p.shape[1] for p in parts)
        return np.concatenate([p[:, :width] for p in parts], axis=0)

    def _same_text(self, a, b):
        """Is the text in these two grabs finished changing? Compared on the ink
        mask, so a read is only trusted once every stroke has arrived."""
        x = a if isinstance(a, np.ndarray) else self._cards_ink(a)
        y = self._cards_ink(b)
        return x.shape == y.shape and (x != y).mean() < CUBES_INK_SETTLED

    @staticmethod
    def _has_text(img):
        """Does the crop contain stat-line text? On a re-roll the panel
        vanishes for a moment and comes back, so the first 'change' the
        detector sees is often the BLANK. A real panel is 2-5% text ink
        (bright + desaturated pixels, the OCR mask); a blank is ~0%."""
        return CubesApp._ink(img).mean() >= CUBES_MIN_TEXT_INK

    def _settle(self, img):
        """Return a grab taken once the panel is BACK (has text) and two
        consecutive polls agree (it has finished redrawing) - or, if it keeps
        animating, CUBES_STILL_MAX after the text came back; or the latest
        grab after CUBES_SETTLE_MAX."""
        # On a cube type that repaints the previous roll's lines after the blank
        # (Bright), what is on screen now may still be the last roll's. Wait
        # that window out first. Glowing does not do it, so it waits 0.
        if self.profile.stale_window:
            time.sleep(self.profile.stale_window)
            img = _grab(self.region)
        prev = self._cards_ink(img)
        deadline = time.perf_counter() + CUBES_SETTLE_MAX
        text_since = None
        while self.looping and self._running and time.perf_counter() < deadline:
            time.sleep(CUBES_CHANGE_POLL)
            img = _grab(self.region)
            cur = self._cards_ink(img)
            has_text = cur.mean() >= CUBES_MIN_TEXT_INK
            # Enough text to be a panel, and not one stroke different from the
            # frame before it: the lines have finished drawing.
            if has_text and self._same_text(prev, img):
                return img
            if has_text:
                # Something in the card keeps moving - a glow, a sparkle, a
                # cursor. Waiting for perfect stillness would cost the whole
                # 1.5 s every roll, so give the text a bounded moment instead.
                text_since = text_since or time.perf_counter()
                if time.perf_counter() - text_since >= CUBES_TEXT_SETTLE_CAP:
                    self._settle_capped += 1
                    return img
            else:
                text_since = None
            prev = cur
        return img

    def _on_hit(self, hit):
        rank = (self.tiers[0] or "").capitalize()
        summary = f"{rank} {hit[0]} {hit[1]}".replace("  ", " ").strip()
        card = f"AFTER #{self._shown_panel + 1}" if len(self.panels) > 1 else "AFTER"
        tail = "" if self.profile.commit_on_match else f" - it's showing in {card}; pick it and close the dialog to keep it (Reset would roll it away)."
        self._stop_loop(f"Got it after {self.rolls} roll(s): {summary}{tail}")
        if self._audio is not None:
            self._audio.play()
        elif self.beep_enabled:
            threading.Thread(target=beep, daemon=True).start()
        if self.discord is not None and self.discord.enabled and self._discord_modes()["cubes"]:
            target = self._activation_target
            if target is not None and not target_is_current(target):
                target = None
            lines = "; ".join(f"{s} {v}" for s, v in self.lines if v) or "no lines read"
            plain = f"{hit[0]} {hit[1]}".strip()          # no tier in the ping - the lines say it all
            self.discord.schedule(f"{plain} after {self.rolls} roll(s) [{lines}]", target)
        self._activation_target = None

    # ---- lifecycle -----------------------------------------------------------
    def stop(self):
        if not self._running:
            return
        self._running = False
        self.looping = False
        self._mouse.unlock()
        for key in ("f7", "f8", "f9", "f10"):
            try:
                keyboard.remove_hotkey(key)
            except (KeyError, ValueError):
                pass
        if self._selector is not None:
            try:
                self._selector.root.destroy()
            except Exception:
                pass
            self._selector = None
        if self.overlay is not None:
            self.overlay.destroy()
            self.overlay = None
        if self._outer.winfo_exists():
            self._outer.destroy()


def build_cubes(host, discord=None, discord_modes=None, audio=None, mirror=None):
    return CubesApp(host, discord=discord, discord_modes=discord_modes, audio=audio, mirror=mirror)


def run_app(args):
    """One window, two tabs - Flames (the reset-dialog watcher) and Cubes.
    Only one mode runs at a time: switching tabs stops the current mode
    (hotkeys, threads, overlay - see OverlayApp.stop) and starts the other
    inside its tab. The last tab is remembered and reopened next launch."""
    root = tk.Tk()
    root.title(f"Maple Tapper Looker {APP_VERSION}")
    root.configure(bg=UI_BG)
    root.resizable(False, False)
    root.option_add("*Font", ("Segoe UI", 10))
    icon, logo = logo_photo(256, root), logo_photo(144, root)
    root.iconphoto(True, icon)
    root._header_images = (icon, logo)          # keep references alive for the window's lifetime

    top = tk.Frame(root, bg=UI_BG, padx=24)
    top.pack(fill="x", pady=(16, 0))
    build_header(top, logo)

    # Discord: one notifier for the whole app, with a switch per tab. The
    # notifier's own enabled flag follows "any tab on"; each tab checks its
    # own switch before scheduling an alert.
    shell_log = {"fn": print}
    discord = DiscordNotifier(log=lambda msg: shell_log["fn"](msg))
    discord_flags = load_discord_modes()
    audio = SharedAudio(log=lambda msg: shell_log["fn"](msg))
    discord_modes = lambda: discord_flags

    style = ttk.Style(root)
    style.theme_use("clam")
    # Conventional tab strip: a baseline the pages sit on, the active tab lifted
    # and merged into the page (same colour, no bottom edge), inactive tabs
    # recessed and dimmer, hover feedback, no focus ring. clam's default draws
    # each tab as a detached chip with a dotted focus rectangle on click.
    style.configure("Mode.TNotebook", background=UI_BG, borderwidth=0, tabmargins=(24, 10, 0, 0),
                    lightcolor=UI_BG, darkcolor=UI_BG, bordercolor=UI_BORDER)
    style.configure("Mode.TNotebook.Tab", background=UI_SURFACE, foreground=UI_MUTED,
                    padding=(26, 9), font=("Segoe UI", 11, "bold"), borderwidth=1,
                    lightcolor=UI_SURFACE, darkcolor=UI_SURFACE, bordercolor=UI_BORDER, focuscolor=UI_BG)
    style.map("Mode.TNotebook.Tab",
              background=[("selected", UI_BG), ("active", UI_BUTTON)],
              foreground=[("selected", UI_TEXT), ("active", UI_TEXT)],
              lightcolor=[("selected", UI_BG)], darkcolor=[("selected", UI_BG)],
              padding=[("selected", (26, 11))],          # lifted: a little taller than its neighbours
              expand=[("selected", (0, 0, 0, 2))])       # ...and overlapping the baseline so it merges
    style.layout("Mode.TNotebook.Tab", [("Notebook.tab", {"sticky": "nswe", "children": [
        ("Notebook.padding", {"side": "top", "sticky": "nswe", "children": [
            ("Notebook.label", {"side": "top", "sticky": ""})]})]})])   # drop Notebook.focus -> no dotted ring
    notebook = ttk.Notebook(root, style="Mode.TNotebook")
    notebook.pack(fill="both", expand=True)
    tabs = {}
    for mode, title in (("flames", "Flames"), ("cubes", "Cubes"), ("log", "Log"), ("settings", "Settings"),
                        ("help", "Help"), ("updates", "Updates")):
        tabs[mode] = tk.Frame(notebook, bg=UI_BG)
        notebook.add(tabs[mode], text=f"  {title}  ")
    modes = list(tabs)
    log_append = build_log_tab(tabs["log"])
    build_help_tab(tabs["help"])
    build_sections_tab(tabs["updates"], UPDATE_LOG)
    mirrors = {m: (lambda line, m=m: log_append(f"{line[:21]}[{m.capitalize()}] {line[21:]}")) for m in ("flames", "cubes")}
    build_settings(tabs["settings"], discord, discord_flags, audio, lambda msg: shell_log["fn"](msg))

    state = {"mode": None, "app": None}

    def start(mode):
        if state["app"] is not None:
            state["app"].stop()
        state["mode"], state["app"] = mode, None
        state["app"] = (run_flames(args, tabs["flames"], discord, discord_modes, audio, mirrors["flames"])
                        if mode == "flames"
                        else build_cubes(tabs["cubes"], discord, discord_modes, audio, mirrors["cubes"]))
        # route the notifier's log lines into the active tab's own log
        shell_log["fn"] = getattr(state["app"], "_log", None) or (lambda m: state["app"]._set_status(m))
        save_mode(mode)
        if state.get("size") is None:
            # Size the window ONCE, for the taller tab, so switching never resizes
            # it and it doesn't open small on Cubes then jump when Flames starts.
            # Flames is the taller one; measure its content off-screen if we
            # didn't open on it.
            root.update_idletasks()
            if mode != "flames":
                # Build Flames' widgets only (no threads, no hotkeys, no OCR) into
                # its hidden tab, measure, tear them down again.
                probe = OverlayApp(load_region() or default_region(), enter_spam=False, audio=audio)
                probe._build_window(tabs["flames"])
                root.update_idletasks()
                h = root.winfo_reqheight()
                probe.overlay.destroy()
                probe._outer.destroy()
                root.update_idletasks()
            else:
                h = root.winfo_reqheight()
            state["size"] = (max(APP_WIDTH, root.winfo_reqwidth()), h)
            root.geometry("%dx%d" % state["size"])
            root.minsize(*state["size"])

    def on_tab_changed(_event):
        mode = modes[notebook.index("current")]
        if mode in ("flames", "cubes") and mode != state["mode"]:   # Log/Settings leave the running tab alone
            start(mode)

    def on_close():
        save_window_pos(root.winfo_x(), root.winfo_y())
        if state["app"] is not None:
            state["app"].stop()
        discord.close()
        audio.close()
        root.destroy()

    notebook.bind("<<NotebookTabChanged>>", on_tab_changed)
    root.protocol("WM_DELETE_WINDOW", on_close)
    pos = load_window_pos()                           # ...and where it was left
    if pos:
        # Only if it still lands on a screen: a monitor that has been unplugged
        # since must not leave the window somewhere you cannot reach it. The
        # virtual root covers every monitor, so one box is enough for all.
        w, h = root.winfo_vrootwidth(), root.winfo_vrootheight()
        if -APP_WIDTH < pos[0] < w - 80 and -20 < pos[1] < h - 80:
            root.geometry(f"+{pos[0]}+{pos[1]}")
    notebook.select(tabs[load_mode() or "flames"])    # reopen on the tab used last time
    if state["app"] is None:            # selecting the already-current tab fires no event
        start(modes[notebook.index("current")])
    try:
        root.mainloop()
    except KeyboardInterrupt:
        on_close()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Green OCR box — reads '+<number>' deltas inside it.")
    parser.add_argument("--region", nargs=4, type=int, metavar=("L", "T", "W", "H"))
    parser.add_argument("--once", action="store_true", help="read once and print the result, no overlay")
    parser.add_argument("--interval", type=float, default=MIN_READ_GAP,
                         help="extra delay in seconds between OCR reads on top of screenshot+OCR time "
                              "(default: 0.0 = back-to-back, as fast as possible)")
    parser.add_argument("--reselect", action="store_true", help="re-open the region selector even if a region is saved")
    parser.add_argument("--no-enter-spam", action="store_true", help="disable automated Enter/click input; F9 still controls OCR")
    parser.add_argument("--enter-interval", type=float, default=ENTER_INTERVAL, help="seconds between spammed Enter presses (default: 0.16 = 160ms)")
    parser.add_argument("--click-interval", type=float, default=CLICK_INTERVAL, help="seconds between spammed left-clicks (default: 0.24 = 240ms)")
    parser.add_argument("--enter-hotkey", default=ENTER_HOTKEY, help="global Enter-spam on/off hotkey (default: f9)")
    parser.add_argument("--beep-hotkey", default=BEEP_HOTKEY, help="global beep mute/unmute hotkey (default: f10)")
    parser.add_argument("--elevate", action="store_true",
                         help="re-launch this script as Administrator (fixes F9 not responding "
                              "while an elevated game window has focus) — on by default, see --no-elevate")
    parser.add_argument("--no-elevate", action="store_true",
                         help="skip the automatic UAC elevation prompt on startup")
    parser.add_argument("--no-capture-check", action="store_true",
                         help="skip the startup re-check of the previous run's debug captures")
    parser.add_argument("--mode", choices=("flames", "cubes"),
                         help="open on this tab instead of the last one used")
    parser.add_argument("--check-captures", action="store_true",
                         help="re-check the previous run's debug captures and print the result, no overlay")
    args = parser.parse_args()

    # Ahead of the elevation prompt on purpose: grading saved screenshots needs no
    # admin rights, and no saved region either, so neither should be demanded for it.
    if args.check_captures:
        def _progress(done, total):
            print(f"\r  Re-checking captures: {done}/{total}", end="", flush=True)
        summary = check_pending_captures(on_progress=_progress)
        if summary["checked"]:                      # only if a progress line was actually drawn
            print("\r" + " " * 40 + "\r", end="")
        print(format_check_summary(summary))
        sys.exit(0)

    # Auto-elevate by default so F9 keeps working even while an elevated game
    # window has focus, with no manual step (opening as admin, etc.) needed.
    if platform.system() == "Windows" and not args.no_elevate and not _is_admin():
        print("  Not running as Administrator — re-launching elevated (UAC prompt incoming)...")
        print("  (pass --no-elevate to skip this)")
        _relaunch_as_admin()

    if args.mode:
        save_mode(args.mode)
    run_app(args)
