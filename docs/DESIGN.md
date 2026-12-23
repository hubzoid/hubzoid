# Console design baseline

The Console and the chat app follow the Hubzoid app theme from Hubzoid Studio:
Inter body text, JetBrains Mono commands, a white page, dark ink and the original
orange accent. Small text and filled buttons in light mode use the stronger
`#B5471F` accent. Semantic colours identify success, warning, error and
information with accompanying words or icons. Information is orange, never blue.

## Where the colours come from

`hubzoid/chat/hubzoid-theme.json` is the built-in theme: a byte copy of Studio's
`hubzoid-theme-app.json` export, with light, dark and black (OLED) palettes of the
35 tokens in `hubzoid/chat/theme.py`. Change the theme in Studio
(`tokens/tokens.json`, app part), build Studio, copy the file here, and update
`STUDIO_EXPORT` (Studio commit and sha256) in `tests/test_chat_theme_source.py`.
That test fails on a hand edit, and checks the file's shape and contrast, the
first-paint colours of all three modes, and that the places below still read it.

- `hubzoid/chat/theme.py` loads it as `BUILTIN`. A deployment whose
  `branding/theme.json` overrides colours in a mode keeps filling that mode from
  `LEGACY`, the palette it was checked against before Studio's export, so its
  look does not move under it. Black is filled from dark, so dark overrides keep
  the legacy black too; black-only overrides keep the legacy black and leave dark
  on `BUILTIN`. Modes without colour overrides get `BUILTIN`.
- `portal/src/lib/theme.ts` builds the Console's Ant Design base theme from the
  same file. The active theme from `/api/chat/theme` is layered on top.
- `portal/src/app/app.css` and `portal/src/portal.css` hold the first-paint
  values (before `/api/chat/theme` answers). The test fails if they differ from
  the built-in theme.
- Built-in cards (`hubzoid/apps/config.py`), the connect pages
  (`hubzoid/connect_journey/pages.py`) and the offline page
  (`hubzoid/chat/devices.py`) take their colours from the theme by role. The
  offline page uses the deployment's active theme.

Colours that are not theme colours stay where they are and say why: the logo
orange (`--hz-brand`), chart neutrals, the white behind artifact frames, and
third-party sign-in logos.

`portal/src/lib/theme.ts` maps these tokens to Ant Design. `portal.css` owns the
shell and small layout overrides, including Ant Design 6 alert title classes.
One main landmark, labelled theme radios, readable output and compact messages
apply throughout. The Console does not duplicate the chat app's account system.

Inter is a byte-identical local snapshot of Studio's
`assets/fonts/inter-latin-variable.woff2`; its SIL OFL notice is adjacent in
`portal/src/assets/brand/fonts/Inter-OFL.txt`. Brand PNGs retain the existing
Studio snapshots. Builds do not read sibling repositories or request web fonts.
The build emits both font license notices under `portal_dist/licenses/`, so they
also accompany the fonts in wheels and deployed installations.

## Dark and black themes

Dark uses a neutral near-black page (#111113), panels (#151516), raised menus
(#222224), quiet lines (#29292E), Signal Orange (#E5572A) with near-black
button text, and secondary text at #B5B5BC. Status pairs are deep tinted
backgrounds with light text, for example success #9FD0AE on #17261C and warning
#E6C283 on #2B2518. Black (OLED) keeps dark's colours on true black surfaces.
Ant Design's preset tags use the same status pairs in every mode. The Studio PNG
wordmark includes transparent padding; Console shows the original mark at its
readable size instead of shrinking that padding into the compact header.

## Admin Console navigation and access forms

The chat sidebar places Admin Console immediately above the profile, with an
icon and tooltip in its collapsed layout. Visibility follows the authenticated
administration check and updates after sign-in/sign-out and sidebar replacement.
The capability picker uses concise labels, visible restriction states and
accessible help buttons instead of persistent descriptive paragraphs.
