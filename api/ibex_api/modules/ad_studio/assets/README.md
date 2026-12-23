# Flyer assets

Saved, approved assets for Ad Studio's flyer templates (see `flyer_templates.json`).
The composer (`skills/flyer_compositing_skill.py`) places them as-is; the image
model never redraws them.

## `flyers/`

| File | What | Source | Replace with original? |
|---|---|---|---|
| `agfintax-logo.png` | AG FinTax logo | Growth Suite logo file | No |
| `webinar-badge.png` | FREE LIVE WEBINAR badge | Cut from the webinar reference flyer (303x94) | Yes |
| `speaker-anil-grandhi.png` | Anil Grandhi photo | Cut from the webinar reference flyer (180x194) | Yes |
| `speaker-awards.png` | Top 20 CEOs / Forbes Finance Council badges | Cut from the webinar reference flyer (150x80) | Yes |
| `icon-calendar.png`, `icon-clock.png` | Date/time row icons | Cut from the webinar reference flyer | Yes |
| `icon-footer-navy-*.png` | Navy contact strip icons | Cut from the webinar reference flyer | Yes |
| `icon-footer-blue-*.png` | Blue contact strip icons | Cut from the service reference flyer | Yes |
| `icon-service-*.png` | CPA-Reviewed / Accurate / Timely Filing icons | Cut from the service reference flyer | Yes |

The cut assets are small, so they look soft at full size. To upgrade one, drop
a higher-resolution original in with the same file name (PNG, transparent or
white background) and set its `needs_original` to `false` in
`flyer_templates.json`. A logo file that already includes the
"Financial & Tax Services" tagline would need `logo_tagline` cleared there.

## `fonts/`

Roboto (Black, Bold, Bold Italic, Medium, Regular), Apache License 2.0. Bundled
so flyers render the same locally and in the slim Docker image, which has no
system fonts.

`NotoColorEmoji.ttf` (Google Noto Color Emoji, SIL Open Font License,
`OFL-NotoColorEmoji.txt`) draws emoji in flyer text, which Roboto lacks.
Multi-part emoji (skin tones, family groups, flags) are drawn as their first
emoji only, since Pillow here has no text-shaping library (raqm).
