// The calibration ring, read from the DOM (cdp.mjs "js:$(cat tools/smoke/ring.js)"): every dot
// on the seeded overview, the height of the line it sits on with the cal-* rules on and off, the
// four states hand-rendered on the live endpoint, and the endpoint page's head. Result: __ring.
(async () => {
  const M = localagentsMonitor;
  const q = (s) => Array.from(document.querySelectorAll(s));
  const REACH = 3; // 1 px gap + 2 px ring
  const rules = [];
  for (const sheet of document.styleSheets) for (const r of sheet.cssRules) {
    if (r.selectorText && r.selectorText.indexOf("cal-") >= 0) rules.push([r, r.style.cssText]);
  }
  const read = (root) => q(root + " .sdot").map((e) => {
    const s = getComputedStyle(e), d = e.getBoundingClientRect();
    const line = e.parentElement, l = line.getBoundingClientRect(), next = e.nextElementSibling.getBoundingClientRect();
    return { endpoint: e.closest("[data-endpoint]").dataset.endpoint, cls: e.className, title: e.title,
      aria: e.getAttribute("role") + "/" + e.getAttribute("aria-label"),
      dot: d.width + "x" + d.height, fill: s.backgroundColor,
      ring: s.outlineStyle === "none" ? null : s.outlineWidth + " " + s.outlineStyle + " " + s.outlineColor,
      offset: s.outlineOffset, animation: s.animationName, lineHeight: l.height,
      cardHeight: e.closest(".endpoint").getBoundingClientRect().height,
      // the whole ring is inside a line that clips, and clear of the name beside it
      unclipped: getComputedStyle(line).overflowX !== "hidden" || (d.left - REACH >= l.left - 0.01
        && d.top - REACH >= l.top - 0.01 && d.bottom + REACH <= l.bottom + 0.01),
      clearOfName: next.left - (d.right + REACH) };
  });
  const heights = (list) => list.map((d) => d.lineHeight + "/" + d.cardHeight).join(" ");
  const off = (fn) => {
    rules.forEach(([r]) => { r.style.cssText = ""; });
    const got = fn();
    rules.forEach(([r, text]) => { r.style.cssText = text; });
    return got;
  };
  const seeded = read("#hosts");
  const bare = off(() => read("#hosts"));
  const snap = JSON.parse(JSON.stringify(M.state.snap));
  const four = ["none", "calibrated", "needs_recalibration", "calibrating"].map((state) => {
    const s = JSON.parse(JSON.stringify(snap));
    s.hosts[0].endpoints[0].calibration = { state: state, at: state === "none" ? null : snap.now - 86400 };
    M.render(s);
    return read("#hosts")[0];
  });
  const gone = JSON.parse(JSON.stringify(snap));
  gone.hosts.forEach((h) => h.endpoints.forEach((ep) => { ep.calibration = null; }));
  M.render(gone);
  const noFact = read("#hosts");
  M.render(snap);
  location.hash = "#/endpoint/dgx1-a";
  await new Promise((r) => setTimeout(r, 1500));
  const detail = read("#detail");
  const detailBare = off(() => read("#detail"));
  const rings = (list) => new Set(list.map((d) => d.ring)).size;
  window.__ring = { seeded, bare, four, noFact, detail, reducedMotion: matchMedia("(prefers-reduced-motion: reduce)").matches,
    gates: {
      threeRings: seeded.length === 3 && rings(seeded) === 3 && seeded.every((d) => d.ring),
      rulesOff: rules.length >= 5 && bare.every((d) => d.ring === null),
      sameHeights: heights(seeded) === heights(bare) && heights(detail) === heights(detailBare)
        && new Set(four.map((d) => d.lineHeight + "/" + d.cardHeight)).size === 1,
      dotStays: seeded.concat(four, noFact, detail).every((d) => d.dot === "8x8"),
      unclipped: seeded.concat(four, detail).every((d) => d.unclipped && d.clearOfName >= 0),
      noFactNoRing: noFact.every((d) => d.ring === null && !/cal-/.test(d.cls)),
      detailHead: detail.length === 1 && detail[0].cls === "sdot sdot-down cal-needs_recalibration",
    } };
})()
