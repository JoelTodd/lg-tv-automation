---
name: lg-tv-control
description: Inspect or change LG TV settings that exist only in its menus (Game Optimizer dashboard, HDMI settings, 4:4:4, Deep Colour, picture submenus) by taking screenshots and pressing single remote keys, and diagnose TV/display problems outside normal lg-tv-play playback.
---

# LG TV control

Normal playback needs no menu work: `lg-tv-play MOVIE` sets everything through
APIs. Start any diagnosis with `lg-tv-play --doctor` (read-only, under a
second). Use this skill only for state that is visible in TV menus alone.

## One action per command

From the repository root:

```bash
.venv/bin/python -m lg_tv_automation.remote observe
.venv/bin/python -m lg_tv_automation.remote button ADVANCE_SETTING
.venv/bin/python -m lg_tv_automation.remote button DOWN --settle 0.5
.venv/bin/python -m lg_tv_automation.remote launch com.webos.app.gameoptimizer
.venv/bin/python -m lg_tv_automation.remote done
```

Each prints one JSON object: `ok`, `action_applied`, `screenshot` (a private
JPEG path) and `current_app`. **Read the screenshot before choosing the next
action.** Keys: UP DOWN LEFT RIGHT ENTER BACK MENU QMENU ADVANCE_SETTING.
HOME and EXIT are refused: on a bare HDMI screen they open the TV's home menu.
Launch accepts only `com.webos.app.gameoptimizer` and `com.webos.app.hdmi1`–`4`.
`--settle` (0–3 s) is the wait before the screenshot; if the image is
mid-animation, `observe --settle 0.5`.

## Rules

- Navigate from what the latest screenshot shows: labels and focus. Don't
  rely on remembered menu positions, counts or batches of keys; layouts shift
  (General's layout changes after visiting Game Optimiser).
- If focus is unclear, press one directional key and compare. If lost, BACK.
  Never repeatedly toggle a control to find out what it does.
- Before changing anything, note its visible value. Change only what the user
  asked for and check the displayed result. Inspection must not enable Game
  Optimizer just to reveal greyed-out controls.
- `action_applied: "unknown"` means the key may have been sent. Observe before
  repeating. An API acknowledgement isn't proof of a visible change; a
  black/DRM screenshot isn't evidence of anything.
- Finish by closing every overlay with single BACK presses until the bare
  desktop shows, then `done`. Overlays sit on top of the HDMI app, so
  `done` (which returns to HDMI 1 if another app is in front) won't close them.
- Restore any temporary changes and verify them visually.
- Don't touch network, pairing, firmware, factory reset or input source
  unless asked. The commands share lg-tv-play's lock, so they fail while a
  movie is playing.
- Screenshots show the desktop and may contain private information. They stay
  in `~/.local/state/lg-tv-automation/screenshots/`; delete them when done and
  never commit them.

Profile values, the EDID override and known issues:
[docs/workstation.md](../../../docs/workstation.md). Why each automated TV
step exists: [docs/architecture.md](../../../docs/architecture.md).
Boot/EDID/firmware changes need the user's explicit request.
