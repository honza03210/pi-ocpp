# Android widget with KWGT (free)

[KWGT Kustom Widget Maker](https://play.google.com/store/apps/details?id=org.kustom.widget)
is free on Google Play. The free version builds your own widgets in its editor; only
*importing* a ready-made `.kwgt` file needs the paid Pro key, so this guide builds it by hand
(about 5 minutes). It reads the Pi's public widget address:

    https://yappr.cz/api/widget          (English: add ?lang=en)

Everything below is typed into KWGT's formula editor (the **calculator** icon next to a
text field). A formula is written between `$` signs; `wg(url, json, ".head")` fetches the
address and picks one value from it.

## 1. Add the widget

1. Long-press the home screen → **Widgets** → **KWGT** → pick the 4×2 size → drop it.
2. Tap the empty widget: the KWGT editor opens on it.
3. **Background** tab: a colour such as white (or dark grey), rounded corners 16.
4. **Items** tab → **+** → **Stack Layout**, type **Vertical**, spacing 4. Add the items
   below into this stack (tap the stack, then **+**).

## 2. The items

**Top line** – Text, size 12, colour grey:

    $"● Nabíječka · " + wg("https://yappr.cz/api/widget", json, ".time")$

To colour the dot by the state, set the text colour with a formula (the colour field's
calculator icon):

    $if(wg("https://yappr.cz/api/widget", json, ".tone") = bad, #B3261E, wg("https://yappr.cz/api/widget", json, ".tone") = warn, #A15C00, wg("https://yappr.cz/api/widget", json, ".tone") = idle, #6B6B6B, #0F6B5C)$

**Status** – Text, size 20, bold:

    $wg("https://yappr.cz/api/widget", json, ".head")$

**Detail** – Text, size 12, grey:

    $wg("https://yappr.cz/api/widget", json, ".sub")$

**Live values** – Text, size 14, semibold (empty when not charging):

    $wg("https://yappr.cz/api/widget", json, ".live")$

**Energy and goal** – Text, size 11, grey:

    $wg("https://yappr.cz/api/widget", json, ".session") + if(wg("https://yappr.cz/api/widget", json, ".goal.text") != "", " · " + wg("https://yappr.cz/api/widget", json, ".goal.text"), "")$

**Goal bar** (optional) – Progress, style flat, height 6, colour green; **Level** formula:

    $wg("https://yappr.cz/api/widget", json, ".goal.progress_pct")$

and in its **Layer** tab set **Visible** to the formula
`$if(wg("https://yappr.cz/api/widget", json, ".goal.progress_pct") != "", ALWAYS, REMOVE)$`.

## 3. Tap to open the page

Select the outer stack → **Touch** tab → **+** → Action **Open link** →
`https://yappr.cz/`.

Save (disk icon, top right). KWGT fetches the address again every few minutes on its own
(Settings → *Update interval*), and when you tap **Reload** in its settings.

## What the address returns

| Field | Example | |
|---|---|---|
| `head` | `Nabíjí 2,1 kW` | the state, ready to show |
| `sub` | `Auto si nebere proud od 05:12` | a detail line, may be empty |
| `tone` | `run` | `run`, `ok`, `idle`, `warn`, `bad`: for a colour |
| `live` | `2,1 kW · 9,6 A · 229 V` | while charging, else empty |
| `session` | `nabito 3,46 kWh` | this session's energy, else empty |
| `goal.text` | `≈ 65 % · cíl 80 %` | when a goal is set (`goal` is `null` otherwise) |
| `goal.progress_pct` | `48` | 0–100, for a bar |
| `power_w`, `current_a`, `phases`, `voltage_v`, `session_wh` | numbers | raw values, `null` when unknown |
| `online`, `status`, `time`, `updated` | | the charger's OCPP status, the Pi's time |
