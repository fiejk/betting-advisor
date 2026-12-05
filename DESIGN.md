---
name: Betting Advisor
description: Desktop dashboard for scanning sports schedules, model signals, and prediction history.
colors:
  main: ["#F4F6FA", "#0D1017"]
  sidebar: ["#FFFFFF", "#0D1017"]
  toolbar: ["#FFFFFF", "#141822"]
  table: ["#FFFFFF", "#141822"]
  table_header: ["#F8FAFC", "#1A1F2B"]
  text: ["#172033", "#F1F5F9"]
  muted: ["#64748B", "#94A3B8"]
  hover: ["#EEF4FF", "#1D2637"]
  selected: ["#DBEAFE", "#1E3A5F"]
  card: ["#FFFFFF", "#141822"]
  border: ["#E2E8F0", "#232A3B"]
  accent: ["#2563EB", "#3B82F6"]
  accent_hover: ["#1D4ED8", "#2563EB"]
  hero: ["#ECFDF5", "#112A25"]
  hero_border: ["#A7F3D0", "#10B981"]
  hero_text: ["#047857", "#34D399"]
  positive: ["#059669", "#10B981"]
  positive_badge: ["#D1FAE5", "#12352B"]
  negative: ["#DC2626", "#F87171"]
  negative_badge: ["#FEE2E2", "#3B2028"]
  unpriced: ["#64748B", "#94A3B8"]
  unpriced_badge: ["#E2E8F0", "#252A35"]
  favorite: ["#B7791F", "#FBBF24"]
typography:
  title:
    fontFamily: "Segoe UI"
    fontSize: "20px"
    fontWeight: 700
  body:
    fontFamily: "Segoe UI"
    fontSize: "13px"
    fontWeight: 400
  label:
    fontFamily: "Segoe UI"
    fontSize: "11px"
    fontWeight: 400
rounded:
  flat: "0px"
  compact: "8px"
  control: "10px"
  card: "12px"
spacing:
  tight: "4px"
  compact: "8px"
  badge: "10px"
  control: "12px"
  card: "16px"
  section: "20px"
  shell: "24px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "#FFFFFF"
    rounded: "{rounded.control}"
    height: "36px"
  card:
    backgroundColor: "{colors.card}"
    rounded: "{rounded.card}"
    padding: "16px"
tree:
  rowHeight: "36px at 96 DPI, scaled by Tk DPI"
---

# Design System: Betting Advisor

<!--
THESIS: Put schedule, model signals, and historical performance in one scan; avoid a utility-first, low-contrast layout.
OWN-WORLD: Graphite or cool-white surfaces, blue controls, emerald positive signals, Segoe UI, 1px borders, and 12px corners.
STORY: Operators scan current events and recommendations, then open a match to inspect analysis and stake sizing.
FIRST VIEWPORT: Fixed left navigation; refresh and market controls; four KPI cards; dense, sortable event table.
FORM: Operate-mode desktop SaaS dashboard, using the user-pinned light/dark palette and familiar dashboard conventions.
-->

## Overview

**Creative North Star: "Matchday Operations Desk"**

Betting Advisor is an operational dashboard for reviewing sports schedules,
bookmaker lines, model recommendations, and historical results. The interface
prioritizes scan speed and decision context: a persistent navigation rail,
compact KPI cards, a sortable event table, and a focused event detail window.

The visual language is calm and precise rather than promotional. Blue marks
primary actions and current selections; emerald marks positive indicators.
Light and dark modes share the same hierarchy and component shapes.

**Key Characteristics:**
- High-contrast surfaces with thin, consistent borders.
- Compact data presentation balanced by 16–20px block spacing.
- Shared typography, controls, and status colors across the dashboard and event cards.

## Colors

The palette below is the source of truth for `ui_theme.THEME_COLORS`. Each pair
is ordered light mode, then dark mode.

| Token | Light | Dark | Use |
|---|---|---|---|
| `main` | `#F4F6FA` | `#0D1017` | Application canvas |
| `sidebar` | `#FFFFFF` | `#0D1017` | Navigation rail |
| `toolbar`, `table`, `card` | `#FFFFFF` | `#141822` | Surfaces and cards |
| `table_header` | `#F8FAFC` | `#1A1F2B` | Table headings |
| `text` | `#172033` | `#F1F5F9` | Primary text |
| `muted` | `#64748B` | `#94A3B8` | Supporting text |
| `border` | `#E2E8F0` | `#232A3B` | Thin panel and card borders |
| `accent` | `#2563EB` | `#3B82F6` | Primary actions and controls |
| `accent_hover` | `#1D4ED8` | `#2563EB` | Primary-action hover |
| `hover` | `#EEF4FF` | `#1D2637` | Row and secondary-control hover |
| `selected` | `#DBEAFE` | `#1E3A5F` | Active navigation and selection |
| `favorite` | `#B7791F` | `#FBBF24` | Saved-match indicator |
| `hero` | `#ECFDF5` | `#112A25` | Positive advice surface |
| `hero_border` | `#A7F3D0` | `#10B981` | Positive advice border |
| `hero_text` | `#047857` | `#34D399` | Text on positive advice surface |
| `positive` | `#059669` | `#10B981` | Positive verdicts and metrics |
| `positive_badge` | `#D1FAE5` | `#12352B` | Positive status badge |
| `negative` | `#DC2626` | `#F87171` | Negative verdict text |
| `negative_badge` | `#FEE2E2` | `#3B2028` | Negative status badge |
| `unpriced` | `#64748B` | `#94A3B8` | Missing/insufficient-data text |
| `unpriced_badge` | `#E2E8F0` | `#252A35` | Missing/insufficient-data badge |

### Status-color rules
- **Positive:** use emerald text/badge and the `hero` surface only for the
  structured `positive` status (`СТАВИТЬ`).
- **Negative:** use `negative` text and `negative_badge` for `ПРОПУСТИТЬ`;
  keep the surrounding advice card neutral (`table`).
- **Unpriced:** use muted gray and `unpriced_badge` for unavailable lines or
  `НЕДОСТАТОЧНО ДАННЫХ`; keep the surrounding advice card neutral.
- **Interaction:** blue is reserved for primary actions and selected states;
  gold marks saved matches. Neither color substitutes for a verdict color.

## Typography

**Display Font:** Segoe UI  
**Body Font:** Segoe UI  
**Label Font:** Segoe UI

**Character:** Familiar system typography keeps the dense desktop interface readable and native-feeling.

### Hierarchy
- **Headline** (bold, 18–20px): Product, page, and event titles.
- **Title** (bold, 13–14px): Card headings and section labels.
- **Body** (regular, 12–13px): Analysis copy, controls, and explanatory text.
- **Label** (regular or bold, 9–11px): KPI descriptors, navigation counts, and metadata.

Sizes in this document are design pixels at 96 DPI. `ui_theme._font` passes
them to `CTkFont` as point sizes 1:1 (a 13px design size renders as 13pt);
Tk applies the Windows DPI scale on top. `ttk.Treeview` row height starts at
36 logical pixels and scales using `tk scaling`, so rows retain their intended
physical size on high-DPI displays.

## Layout

The desktop shell uses a fixed 270px navigation rail beside a flexible content area.
The match view stacks refresh/filter controls, four evenly sized KPI cards, and
the sortable event table. The main window keeps a 1100×650 minimum size; event
cards use a focused two-column header and vertically stacked analysis, advice,
and market sections. Major blocks use 16–20px outer spacing; compact controls
and badges use 8–12px spacing.

## Elevation & Depth

The interface is flat by default and does not rely on shadows. Depth comes from
contrasting surface colors and restrained 1px borders. Hover and selected states
use a soft surface tint; no glow or gradient is used.

## Shapes

Cards and major containers use the shared 12px card radius with 1px borders.
Buttons and segmented controls use the shared 8–10px compact/control radii.
KPI and event-detail badges use compact rounded corners; table rows remain
square for clear alignment.

## Components

### Buttons
- **Shape:** 9–10px radius.
- **Primary:** Blue fill for refresh and save actions, with a 36–38px control height.
- **Hover / Focus:** Darker blue for primary actions; pale or graphite-tinted hover surface for secondary controls.
- **Secondary / Ghost:** Transparent fill at rest, clear text, and a soft hover surface.

### Chips
- **Style:** Rounded, compact label on a neutral card surface; status text uses semantic colors.
- **State:** Selected filters use the blue accent; positive values use emerald.

### Cards / Containers
- **Corner Style:** 12px.
- **Background:** White in light mode; graphite surface in dark mode.
- **Shadow Strategy:** Flat; separation comes from surface contrast and a 1px border.
- **Border:** #E2E8F0 in light mode and #232A3B in dark mode.
- **Internal Padding:** 16px minimum, with 20px around major view content.

### Inputs / Fields
- **Style:** Neutral surface, 1px theme-aware border, Segoe UI text.
- **Focus:** Blue accent treatment provided by the native CustomTkinter control.
- **Error / Disabled:** Keep native disabled states; validation errors use the negative semantic color.

### Navigation
- **Style:** Persistent left rail with product name, favorites, grouped sports, theme switch, and settings.
- **State:** Current destination uses a blue-tinted selected surface; pointer hover uses a softer neutral tint.

### Performance Cards
Four compact cards show active events, betting signals, long-run accuracy, and
overall ROI. Their values are derived from the current schedule and settled
prediction summaries; the accent dot identifies the metric category.

### Event Advice
The event window shares the dashboard's bordered surfaces and type scale.
Outcome, odds, probability, and EV use compact rounded badges; recommended
stake percentage and deposit amount receive the strongest typographic emphasis.

## Do's and Don'ts

### Do:
- **Do** keep the light and dark themes on the same layout and hierarchy.
- **Do** use blue for primary actions and selection, and emerald for positive signals.
- **Do** maintain readable text contrast against each mode's surface colors.
- **Do** preserve table density, sorting affordances, and visible market context.

### Don't:
- **Don't** use thick colored borders, decorative gradients, or shadows as a substitute for hierarchy.
- **Don't** use positive green for neutral information or blue as a generic decoration.
- **Don't** let the KPI cards or event advice hide the underlying schedule and market data.
