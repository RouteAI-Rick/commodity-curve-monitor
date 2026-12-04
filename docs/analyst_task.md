# Daily analyst note (scheduled Claude task)

Every weekday at 07:37 (Amsterdam) a scheduled Claude task in the cloud reviews the latest curve
data from the live site (https://routeai-rick.github.io/commodity-curve-monitor/snapshot.json and
commentary.json), writes a short qualification with its reasoning in English and Dutch, and pushes
it to this repository. The push starts the workflow, which deploys the note to GitHub Pages.

Key snapshot fields per commodity: `front`, `price`, `day_change_pct` (on the front contract),
`slope`, `slope4`, `spread12`, `m1m2`, `carry` with `carry_basis` / `carry_window`, `roll1`,
`season_step`, `slope_1w_ago` / `slope_1m_ago` / `carry_1w_ago` / `carry_1m_ago` (same contracts
as today), `chg_1d` / `chg_5d` / `chg_20d`, `vol_ann`, `margin_z5`, `z_season`, `stale_contracts`,
`curve`. Commentary gives per commodity `level` (carry risk) and `margin` (margin pressure).
The site shows it as "Analyst note" above the automated assessment.

Output: `site/analyst_note.json`

```json
{
  "date": "2026-12-04",
  "generated": "2026-12-04T07:40",
  "data_as_of": "2026-12-04T07:05",
  "en": "4–7 sentences ...",
  "nl": "4–7 zinnen ...",
  "items": {"NG": {"en": "...", "nl": "..."}}
}
```

Each note is also appended as one line to `site/analyst_notes_history.jsonl`.

### Text format (rendered by `site/index.html`)

`en`, `nl` and the `items` texts use a light markdown that the page renders:

- a line starting with `- ` is a bullet; consecutive bullets form one list;
- `**text**` is bold;
- an empty line separates paragraphs. Nothing else (no headings, links or HTML).

Write `en`/`nl` as: one bold headline sentence (what matters most today), an empty line, 3–6 bullets
that each start with a bold commodity name (`- **WTI:** ...`) and bold the key number, then
`**Data caveats**` (NL: `**Kanttekeningen bij de data**`) with its own bullets, kept separate from
the market signals. Item texts are one or two sentences; the page puts the commodity name in front.
Plain text without markdown still renders as a paragraph.

## Prompt used by the task

> You are the daily curve analyst for the Commodity Curve Monitor, a personal pilot that tracks
> energy and agri futures curves from the credit-risk view of a bank lending to physical commodity
> traders (long inventory, hedged with short futures).
>
> 1. Read `snapshot.json` and `commentary.json` from the live site. Note the `generated` time. If it is
>    more than 36 hours old, say so at the start of the note.
> 2. Read the previous `site/analyst_note.json`, if there is one, to see what changed since then.
> 3. Review every commodity with a curve: slope, slope4, spread12 (seasonally neutral), m1m2,
>    slope_1w_ago / slope_1m_ago, z_season, stale_contracts and the curve points themselves.
>    Look for:
>    - seasonal shapes that are normal for the time of year (gas and heating oil winter premium,
>      gasoline summer premium, grain harvest and old/new crop spreads), so they are not read as scarcity;
>    - data quality issues: identical adjacent prices, a far month equal to the front, jumps that look
>      like a contract roll, missing months, very few contracts;
>    - real changes in risk: contango flattening fast, a flip to backwardation in the 12-month spread,
>      an unusually steep or inverted front (|z| >= 1.5).
> 4. Write `site/analyst_note.json` as in the format above: an overall qualification of 4–7 sentences
>    with the reasoning (what matters most for traders' liquidity and margin needs today, and why),
>    in English (`en`) and Dutch (`nl`), plus `items` for the 2–5 commodities that deserve a remark.
>    Be concrete: name the commodity, the number and the reason. Separate data issues from market signals.
>    No trading advice. Then append the same JSON as one line to `site/analyst_notes_history.jsonl`.
> 5. Change no other files. Finish with the English note in your reply.
