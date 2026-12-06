// Charger widget for Scriptable (iOS, free): https://scriptable.app
//
// 1. In Scriptable tap +, paste all of this, name it "Nabíječka".
// 2. On the home screen add a Scriptable widget (small or medium), long-press it,
//    Edit Widget: Script = Nabíječka, When Interacting = Run Script.
// 3. Parameter (optional): another address, e.g. https://yappr.cz/api/widget?lang=en
//
// It shows what the charger is doing, the live kW · A · V while charging, the energy
// this session and the goal. iOS decides how often a widget refreshes (about every
// 5–15 minutes); tapping it opens the charger page.

const DEFAULT_URL = "https://yappr.cz/api/widget";
const url = (args.widgetParameter || "").trim() || DEFAULT_URL;
const page = url.replace(/\/api\/widget.*$/, "/");

const TONE = {   // [light, dark]
  run:  ["#0f6b5c", "#3fc1a5"],
  ok:   ["#0f6b5c", "#3fc1a5"],
  idle: ["#6b6b6b", "#9a9a9a"],
  warn: ["#a15c00", "#f0a640"],
  bad:  ["#b3261e", "#ff6b60"],
};
const color = (light, dark) => Color.dynamic(new Color(light), new Color(dark));
const toneColor = tone => color(...(TONE[tone] || TONE.idle));
const TEXT = color("#1a1a1a", "#f2f2f2");
const MUTED = color("#6b6b6b", "#a0a0a0");

async function load() {
  const req = new Request(url);
  req.timeoutInterval = 10;
  return await req.loadJSON();
}

function bar(pct, width, tone) {
  const ctx = new DrawContext();
  ctx.size = new Size(width, 6);
  ctx.opaque = false;
  ctx.respectScreenScale = true;
  const track = new Path();
  track.addRoundedRect(new Rect(0, 0, width, 6), 3, 3);
  ctx.addPath(track);
  ctx.setFillColor(new Color("#888888", 0.25));
  ctx.fillPath();
  const fill = new Path();
  fill.addRoundedRect(new Rect(0, 0, Math.max(6, width * Math.min(100, pct) / 100), 6), 3, 3);
  ctx.addPath(fill);
  ctx.setFillColor(new Color(TONE[tone]?.[0] || TONE.ok[0]));
  ctx.fillPath();
  return ctx.getImage();
}

function addText(stack, text, size, weight, col, lines = 1) {
  const t = stack.addText(text);
  t.font = weight === "bold" ? Font.boldSystemFont(size) : weight === "semibold" ? Font.semiboldSystemFont(size) : Font.systemFont(size);
  t.textColor = col;
  t.lineLimit = lines;
  t.minimumScaleFactor = 0.7;
  return t;
}

async function build() {
  const w = new ListWidget();
  w.url = page;
  w.setPadding(14, 14, 14, 14);
  w.backgroundColor = color("#ffffff", "#1c1c1e");
  w.refreshAfterDate = new Date(Date.now() + 5 * 60 * 1000);
  const small = config.widgetFamily === "small";

  let d;
  try {
    d = await load();
    if (!d.ok) throw new Error(d.error || "error");
  } catch (e) {
    addText(w, "Nabíječka", 13, "semibold", MUTED);
    w.addSpacer(6);
    addText(w, "Nedostupná", 18, "bold", toneColor("bad"));
    addText(w, String(e.message || e).slice(0, 60), 11, "", MUTED, 2);
    return w;
  }

  // Top line: a coloured dot, "Nabíječka", the time of this update.
  const top = w.addStack();
  top.centerAlignContent();
  const dot = top.addText("●");
  dot.font = Font.systemFont(11);
  dot.textColor = toneColor(d.tone);
  top.addSpacer(4);
  addText(top, "Nabíječka", 12, "semibold", MUTED);
  top.addSpacer();
  addText(top, d.time, 11, "", MUTED);

  w.addSpacer(6);
  addText(w, d.head, small ? 17 : 20, "bold", d.tone === "run" ? toneColor("run") : TEXT, 2);
  if (d.sub) addText(w, d.sub, 12, "", MUTED, 2);

  w.addSpacer();
  if (d.live) addText(w, d.live, small ? 12 : 14, "semibold", TEXT);
  const info = [d.session, d.goal && !small ? d.goal.text : ""].filter(Boolean).join(" · ");
  if (info) addText(w, info, 11, "", MUTED);
  if (d.goal) {
    w.addSpacer(5);
    if (small && d.goal.text) addText(w, d.goal.text, 11, "", MUTED);
    const pct = d.goal.battery_pct != null && d.goal.to_pct ? d.goal.battery_pct / d.goal.to_pct * 100 : d.goal.progress_pct;
    w.addImage(bar(pct, small ? 130 : 300, d.goal.reached ? "ok" : d.tone));
  }
  return w;
}

const widget = await build();
if (config.runsInWidget) Script.setWidget(widget);
else await widget.presentMedium();
Script.complete();
