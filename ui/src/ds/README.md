# Design system (vendored)

Copied from the design system **The Honest Agent Design System**, now the Claude
artifact https://claude.ai/artifact/EGybd4zJmGZBc1fATnxaLU (until 2026-12-14 the
standalone Claude Design project `94963a67-cb9a-4a54-9fcf-5068be36c5dc`, since closed),
on 2026-10-01; `tokens/colors.css` and
`components/core/Badge.jsx` updated in both places on 2026-10-04, and the
series palette (`--series-1…5`), `TrendChart` and the quiz → eval rename in
`Heatmap` on 2026-10-05; `Badge`'s `size="sm"`, the dashboard kit's result
page (`ui_kits/dashboard/Detail.jsx`, ported from `src/views/ResultDetail.tsx`)
and the kit's quiz → eval rename on 2026-10-07; bundled fonts (`tokens/fonts/`) and
icons (`components/core/icons.js`, used by `Icon`) on 2026-10-08; the dark `--chart-empty` (lighter, so a heatmap's
"No run" cells show) on 2026-10-14; the `copy` icon on 2026-10-26; `Heatmap`'s tooltip
cost line and on-screen placement, and `Badge`'s "…" for long labels, on 2026-10-27; `Heatmap`'s
pass-count lines (`totals`, `groupLines`, `rowLines`) and fixed tooltip width, `ScoreStat`'s
`count` format, cost delta and alert line, and `Sparkline`'s end dot on 2026-11-03. The design system's `README.md` holds the full guidelines
(palette roles, accuracy buckets, type, voice); follow it when building views.

**Used by the site too.** `site/` (the landing page and docs) imports this folder
through its `@ds` alias, so a change here changes the report and the site; the
site's CI rebuilds it on any change under `ui/src/ds/`. There's no second copy
to keep in step.

- `styles.css` + `tokens/`: tokens as CSS variables, imported once in `main.tsx`.
- `components/`: the components, copied **unchanged**, each `.jsx` with its
  `.d.ts`. Don't edit them here. Change the design in the design system and copy
  again, so updates stay a clean diff. Import them from `./ds` (`index.ts`).
- `globals.d.ts` and `allowUmdGlobalAccess` in `tsconfig.app.json` exist only
  so the copied `.d.ts` files type-check under React 19.

## Where changes go

The design system holds the guidelines (`README.md`) and the `ui_kits/dashboard`
screens; this folder holds a copy of the tokens and components the report is
built from; `src/views/` holds the real screens.

- **Tokens and components:** change them in the design system, then copy them here.
- **Screens:** mock them as artifacts when real data matters (as the result page's
  Trace did), and check them against the guidelines before building. After
  merging, update the matching kit screen so it shows the product as it is.

## Syncing with the design system

Since 2026-12-14 the design system is an artifact made from Claude's "Design
System" type, not a Claude Design project: `DesignSync` and `/design-sync` can't
reach it any more. Its files live under `project/` in the artifact, with the same
paths as before (`project/components/data/Heatmap.jsx`, `project/ui_kits/dashboard/…`,
`project/README.md`). The artifact's `SKILL.md` is the type's own guide to
changing it. Only what was checked on 2026-12-14 is stated here:

1. **Read before you write.** With the Artifact tool, `read` the index
   `project/design-system.json` and every file you'll change (`paths`), and
   compare them with the copy here: people edit the design system too.
2. **Edit copies in one scratch folder**, at their paths under `project/`.
3. **Publish only the files you changed** to the artifact's URL (`root` = that
   folder, `files` = system path → path under it). In the last call, send the
   index read again right before, with its `lastChange` set and every other key
   kept.
4. **The bundle isn't rebuilt for you.** The screens and cards load
   `project/_ds_bundle.js`, which Claude Design used to rebuild after a component
   change. The move carried it over as it was. After changing a component,
   rebuild it here (Vite in lib mode, `src/ds/index.ts` as an IIFE named
   `TheHonestAgentDesignSystem_94963a`, React as the global `React`, plus a small
   `ReactJSXRuntime` shim) and publish it with the component.
5. Update this README's copy date, and the kit screens when a view's design changed.

The move left the artifact unfinished: its index has `"editing": "off"` and a
`source` entry, so its page offers "Finish setting up", which reorganizes the files
into the type's own format. Not done yet; decide before relying on the page's editor.

Not copied: the `ui_kits/dashboard` reference screens, guideline cards, and
`assets/logo-mark.png` (`Logo` needs it; copy it into `public/` before using
`Logo`).

No external requests at view time: the fonts (`tokens/fonts/`, SIL OFL 1.1) and
the icons the report uses (`components/core/icons.js`, Lucide, ISC) are bundled,
so the built report can ship a strict Content-Security-Policy (`vite.config.ts`).
`Icon` falls back to unpkg (`lucide-static@0.469.0`) for any other name, which
that policy blocks: add an icon to `icons.js` before using it in the report.
The licences are copied to `public/licenses/`, so they ship with the report.
