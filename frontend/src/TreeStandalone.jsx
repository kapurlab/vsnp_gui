import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { phylotree, computeMidpoint } from "phylotree";
import { sampleTips, stripZc } from "./clade.js";
import { buildLayout, xAxis, tipNamesUnder, searchRows } from "./tree/layout.js";
import {
  fitView, clampView, zoomRows, zoomCols, panBy, revealRows, centreRow,
  LABEL_MIN_ROW_H, REVEAL_ROW_H, MAX_ROW_H,
} from "./tree/view.js";
import {
  drawTree, drawOverview, labelFontSize, PALETTE, THEME,
  INTERNAL_LABEL_MIN_ROW_H,
} from "./tree/draw.js";
import { pickAt } from "./tree/hit.js";
import Elapsed from "./Elapsed.jsx";

const API_BASE = import.meta.env.VITE_API_URL || ".";

const AXIS_H = 26;
const PAD_L = 10;
const OVERVIEW_W = 16;
const ZOOM_STEP = 1.6;

function serveUrl(project, absPath) {
  return `${API_BASE}/api/projects/${encodeURIComponent(project)}/serve?path=${encodeURIComponent(absPath)}`;
}

/**
 * The tree viewer.
 *
 * Drawn on a canvas rather than as SVG, and zoomed on two axes rather than one.
 * Both of those are answers to the same complaint — that a tree of a few
 * thousand tips could not be read at any zoom level, and that a sample you
 * searched for was highlighted somewhere you could not see. See tree/view.js
 * and tree/draw.js for why each of those follows from the rendering model.
 */
export default function TreeStandalone() {
  const params = new URLSearchParams(window.location.search);
  const project = params.get("project") || "";
  const path = params.get("path") || "";

  // Opening defaults a link may set: bootstrap=1 shows support values,
  // midpoint=1 roots at the midpoint once the tree is loaded (input order
  // says nothing about where a root belongs), fit=1 keeps the whole tree in
  // view instead of zooming to the first search hit.
  const wantBootstrap = params.get("bootstrap") === "1";
  const wantMidpoint = params.get("midpoint") === "1";
  const wantFit = params.get("fit") === "1";
  const midpointDoneRef = useRef(false);
  const fitHoldRef = useRef(wantFit);

  const [status, setStatus] = useState(project && path ? "Loading…" : "Missing project or path.");
  const [showBootstrap, setShowBootstrap] = useState(wantBootstrap);
  const [cladogram, setCladogram] = useState(false);
  // The axis unit. Branch lengths are substitutions per site; multiplying by the
  // alignment's column count reads them as SNPs, which is the question actually
  // asked of these trees. null until the sibling alignment has been looked for.
  const [snpsPerUnit, setSnpsPerUnit] = useState(null);
  const [snpAlignment, setSnpAlignment] = useState("");
  const [snpScaleWhy, setSnpScaleWhy] = useState("");
  const [snpScale, setSnpScale] = useState(false);
  const [stripSuffix, setStripSuffix] = useState(true);
  // How sibling clades are stacked: the newick's own order, or ladderized by
  // subtree size (FigTree's Increasing / Decreasing Node Order). "file" is the
  // default because it is the only order that matches what any other viewer
  // shows for this file; the others are a reading aid for a wide tree.
  const [ordering, setOrdering] = useState("file");
  const orderingRef = useRef("file");
  const [rerootMode, setRerootMode] = useState(false);
  // A link may bring its own search term (the Step 2 VP1 view passes a
  // sample name), so the tree opens with that leaf already highlighted.
  const [searchTerm, setSearchTerm] = useState(params.get("search") || "");
  const [hits, setHits] = useState([]);
  const [hitAt, setHitAt] = useState(0);
  const [tables, setTables] = useState([]);
  const [tableChoice, setTableChoice] = useState("");
  const [selection, setSelection] = useState(null); // {index, tips, range}
  const [opening, setOpening] = useState(false);
  const [layout, setLayout] = useState(null);
  const [readout, setReadout] = useState({ rowH: 0, rows: 0, labels: false, internal: false });
  const [groups, setGroups] = useState([]); // {colour, range, n}

  const canvasRef = useRef(null);
  const overviewRef = useRef(null);
  const wrapRef = useRef(null);
  const treeRef = useRef(null);
  const originalNewickRef = useRef("");
  const layoutRef = useRef(null);
  const viewRef = useRef(null);
  const geomRef = useRef({ width: 0, height: 0, padL: PAD_L, padT: AXIS_H, plotW: 0, plotH: 0 });
  const selMaskRef = useRef(null);
  const colourMaskRef = useRef(null);
  const hoverRef = useRef(-1);
  const drawPendingRef = useRef(false);
  const dragRef = useRef(null);

  const displayName = useCallback(
    (n) => (stripSuffix ? stripZc(n) : n),
    [stripSuffix]
  );

  const xFor = useCallback(
    (lay) => xAxis(lay || layoutRef.current || { xLen: [], xTopo: [], maxX: 1 }, cladogram),
    [cladogram]
  );

  // 1 in the tree's own unit; the alignment's column count when the axis is
  // showing SNPs. In topology mode there is no scale to convert — the axis says
  // so instead of drawing a ruler — so the multiplier goes back to 1 there.
  const snpUnit = (snpScale && !cladogram && snpsPerUnit > 0) ? snpsPerUnit : 1;

  // ---- drawing ----------------------------------------------------------

  const paint = useCallback(() => {
    drawPendingRef.current = false;
    const lay = layoutRef.current;
    const view = viewRef.current;
    const canvas = canvasRef.current;
    if (!lay || !view || !canvas) return;
    const geom = geomRef.current;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const { x } = xFor(lay);

    const searchSet = new Set(hits);
    drawTree(ctx, {
      layout: lay, view, geom, x,
      theme: THEME,
      displayName,
      selMask: selMaskRef.current,
      selRange: selection ? selection.range : null,
      searchRows: hits,
      searchRowSet: searchSet,
      currentRow: hits.length ? hits[Math.min(hitAt, hits.length - 1)] : null,
      colourMask: colourMaskRef.current,
      palette: PALETTE,
      hoverIndex: hoverRef.current,
      unitScale: snpUnit,
      unitLabel: snpUnit > 1 ? "SNPs" : "",
      // Gated on the tree, not just on the checkbox: a tree with no internal
      // labels has nothing to draw here whatever the control says.
      showInternalLabels: showBootstrap && lay.nInternalLabels > 0,
      cladogram,
      dense: view.rowH < 1.5,
    });

    const ov = overviewRef.current;
    if (ov) {
      const octx = ov.getContext("2d");
      if (octx) {
        drawOverview(octx, {
          layout: lay, view, geom,
          width: OVERVIEW_W, height: geom.height,
          selRange: selection ? selection.range : null,
          searchRows: hits,
          currentRow: hits.length ? hits[Math.min(hitAt, hits.length - 1)] : null,
          colourRanges: groups.map((g) => [g.range[0], g.range[1], g.colour]),
          theme: THEME,
        });
      }
    }

    const rows = geom.plotH / (view.rowH || 1);
    setReadout((prev) => {
      const next = {
        rowH: view.rowH,
        rows: Math.min(rows, lay.nLeaves),
        labels: view.rowH >= LABEL_MIN_ROW_H,
        internal: view.rowH >= INTERNAL_LABEL_MIN_ROW_H,
      };
      return Math.abs(prev.rowH - next.rowH) < 1e-6 && Math.abs(prev.rows - next.rows) < 0.5
        && prev.labels === next.labels && prev.internal === next.internal ? prev : next;
    });
  }, [hits, hitAt, selection, showBootstrap, cladogram, displayName, groups, xFor, snpUnit]);

  const scheduleDraw = useCallback(() => {
    if (drawPendingRef.current) return;
    drawPendingRef.current = true;
    requestAnimationFrame(paint);
  }, [paint]);

  useEffect(() => { scheduleDraw(); }, [scheduleDraw]);

  const setView = useCallback((next) => {
    const lay = layoutRef.current;
    if (!lay || !next) return;
    viewRef.current = clampView(next, lay, geomRef.current, xFor(lay).max);
    scheduleDraw();
  }, [scheduleDraw, xFor]);

  // ---- sizing -----------------------------------------------------------

  // The label gutter is measured once per tree rather than per frame, and it
  // does NOT change with zoom: a gutter that appeared and vanished as labels
  // came and went would slide the whole tree sideways every time you crossed
  // the threshold.
  const measureGutter = useCallback((lay) => {
    const canvas = canvasRef.current;
    if (!canvas || !lay || !lay.nLeaves) return 80;
    const ctx = canvas.getContext("2d");
    if (!ctx) return 80;
    ctx.font = `${labelFontSize(MAX_ROW_H)}px system-ui, -apple-system, sans-serif`;
    let widest = 0;
    // A sample of tips, not all of them: on 4,611 names the difference in the
    // measurement is a few pixels and the difference in cost is 4,611 text
    // measurements on every reference change.
    const stride = Math.max(1, Math.floor(lay.nLeaves / 300));
    for (let r = 0; r < lay.nLeaves; r += stride) {
      const w = ctx.measureText(displayName(lay.names[lay.leafRows[r]]) || "").width;
      if (w > widest) widest = w;
    }
    return Math.max(60, Math.min(widest + 14, (geomRef.current.width || 800) * 0.42));
  }, [displayName]);

  const resize = useCallback((refit) => {
    const wrap = wrapRef.current;
    const canvas = canvasRef.current;
    const lay = layoutRef.current;
    if (!wrap || !canvas) return;
    const width = Math.max(200, wrap.clientWidth - OVERVIEW_W);
    const height = Math.max(200, wrap.clientHeight);
    const dpr = window.devicePixelRatio || 1;
    for (const [c, w, h] of [[canvas, width, height], [overviewRef.current, OVERVIEW_W, height]]) {
      if (!c) continue;
      c.width = Math.round(w * dpr);
      c.height = Math.round(h * dpr);
      c.style.width = `${w}px`;
      c.style.height = `${h}px`;
      const cx = c.getContext("2d");
      if (cx) { cx.setTransform(1, 0, 0, 1, 0, 0); cx.scale(dpr, dpr); }
    }
    const gutter = lay ? measureGutter(lay) : 80;
    geomRef.current = {
      width, height, padL: PAD_L, padT: AXIS_H,
      plotW: Math.max(50, width - PAD_L - gutter),
      plotH: Math.max(50, height - AXIS_H - 6),
    };
    if (lay) {
      if (refit || !viewRef.current) {
        viewRef.current = fitView(lay, geomRef.current, xFor(lay).max);
      } else {
        viewRef.current = clampView(viewRef.current, lay, geomRef.current, xFor(lay).max);
      }
    }
    scheduleDraw();
  }, [measureGutter, scheduleDraw, xFor]);

  useEffect(() => {
    const wrap = wrapRef.current;
    if (!wrap || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => resize(false));
    ro.observe(wrap);
    return () => ro.disconnect();
  }, [resize]);

  // Switching between branch lengths and topology changes the x axis under a
  // view expressed in x units, so the old window is meaningless: refit x, keep
  // the vertical position the user had scrolled to.
  useEffect(() => {
    const lay = layoutRef.current;
    if (!lay || !viewRef.current) return;
    const keep = { rowH: viewRef.current.rowH, yTop: viewRef.current.yTop };
    const fitted = fitView(lay, geomRef.current, xFor(lay).max);
    setView({ ...fitted, ...keep });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cladogram]);

  useEffect(() => { resize(false); }, [stripSuffix, resize]);

  // Re-stack on an ordering change. A rebuild, not a redraw: the rows every
  // tip sits on are decided during layout, and the selection, the search hits
  // and the clade bands are all row ranges — keeping any of them across a
  // re-stack would highlight whatever happened to land on those rows. The
  // scroll position is kept (refit: false), so the tree does not jump.
  useEffect(() => {
    orderingRef.current = ordering;
    if (treeRef.current) installTree(treeRef.current, { refit: false });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ordering]);

  // ---- loading ----------------------------------------------------------

  const installTree = useCallback((tree, { refit = true } = {}) => {
    treeRef.current = tree;
    const lay = buildLayout(tree.nodes, { ordering: orderingRef.current });
    layoutRef.current = lay;
    if (lay.noBranchLengths) setCladogram(true);
    selMaskRef.current = null;
    colourMaskRef.current = null;
    hoverRef.current = -1;
    setLayout(lay);
    setSelection(null);
    setGroups([]);
    resize(refit);
  }, [resize]);

  useEffect(() => {
    if (!project || !path) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(serveUrl(project, path));
        if (!res.ok) { setStatus(`Fetch failed: HTTP ${res.status}`); return; }
        const newick = (await res.text()).trim();
        if (cancelled) return;
        originalNewickRef.current = newick;
        const tree = new phylotree(newick);
        // phylotree wraps the parsed tree in a synthetic outer node called
        // "root"; left alone it renders as a phantom label beside any genuine
        // `root` outgroup tip.
        if (tree.nodes && tree.nodes.data && tree.nodes.data.name === "root") {
          tree.nodes.data.name = "";
        }
        if (wantMidpoint && !midpointDoneRef.current) {
          midpointDoneRef.current = true;
          try {
            const mid = computeMidpoint(tree);
            if (mid && mid.location) tree.reroot(mid.location, mid.breakpoint || 0);
          } catch (_) { /* a tree the midpoint cannot be computed on is shown as written */ }
        }
        installTree(tree);
        setStatus("");
      } catch (err) {
        setStatus(`Load failed: ${err && err.message ? err.message : err}`);
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!project || !path) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(
          `${API_BASE}/api/projects/${encodeURIComponent(project)}/tree-tables?path=${encodeURIComponent(path)}`
        );
        if (cancelled) return;
        if (!res.ok) {
          // Never fail silently: clade picking is gated on this list, so an
          // endpoint that refuses disables the feature and looks exactly like
          // "clicking the tree does nothing".
          setStatus(`Could not list this tree's SNP tables (HTTP ${res.status}) — `
                    + "clade selection is unavailable.");
          return;
        }
        const data = await res.json();
        if (cancelled) return;
        const list = (data && data.tables) || [];
        setTables(list);
        if (list.length) setTableChoice(list[0].path);
      } catch (err) {
        if (!cancelled) {
          setStatus("Could not list this tree's SNP tables "
                    + `(${err && err.message ? err.message : err}) — `
                    + "clade selection is unavailable.");
        }
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // How many SNPs one unit of branch length is. Its own request, and its own
  // failure: the tree is fully usable in substitutions/site, so nothing here may
  // block or fail the load — a missing alignment just leaves the SNP option off,
  // with the reason on its tooltip.
  useEffect(() => {
    if (!project || !path) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(
          `${API_BASE}/api/projects/${encodeURIComponent(project)}/tree-scale?path=${encodeURIComponent(path)}`
        );
        if (cancelled) return;
        if (!res.ok) {
          setSnpScaleWhy(`the alignment length could not be read (HTTP ${res.status})`);
          return;
        }
        const data = await res.json();
        if (cancelled) return;
        const n = Number(data && data.alignment_length);
        if (Number.isFinite(n) && n > 0) {
          setSnpsPerUnit(n);
          setSnpAlignment((data && data.alignment) || "");
        } else {
          setSnpScaleWhy((data && data.reason) || "the alignment length is unknown");
        }
      } catch (err) {
        if (!cancelled) {
          setSnpScaleWhy("the alignment length could not be read "
                         + `(${err && err.message ? err.message : err})`);
        }
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const fname = path ? path.split("/").pop() : "";
    document.title = fname ? `Tree · ${fname}` : "Tree viewer";
  }, [path]);

  // ---- selection --------------------------------------------------------

  const selectNode = useCallback((index) => {
    const lay = layoutRef.current;
    if (!lay || index == null || index < 0) return;
    const mask = new Uint8Array(lay.n);
    const stack = [index];
    while (stack.length) {
      const i = stack.pop();
      mask[i] = 1;
      for (let c = lay.childStart[i]; c < lay.childStart[i + 1]; c++) stack.push(lay.childIdx[c]);
    }
    selMaskRef.current = mask;
    const tips = sampleTips(tipNamesUnder(lay, index));
    if (!tips.length) {
      selMaskRef.current = null;
      setSelection(null);
      setStatus("That is the reference (root) tip, not a sample — "
                + "click a branch or node inside the tree.");
      scheduleDraw();
      return;
    }
    setStatus("");
    setSelection({
      index,
      tips,
      range: [Math.round(lay.rowMin[index]), Math.round(lay.rowMax[index])],
    });
  }, [scheduleDraw]);

  const clearSelection = useCallback(() => {
    selMaskRef.current = null;
    setSelection(null);
  }, []);

  // ---- pointer ----------------------------------------------------------

  const localPoint = (ev) => {
    const rect = canvasRef.current.getBoundingClientRect();
    return [ev.clientX - rect.left, ev.clientY - rect.top];
  };

  const onPointerDown = (ev) => {
    if (ev.button !== 0) return;
    const [px, py] = localPoint(ev);
    dragRef.current = { px, py, startPx: px, startPy: py, moved: false };
    canvasRef.current.setPointerCapture?.(ev.pointerId);
  };

  const onPointerMove = (ev) => {
    const lay = layoutRef.current;
    const view = viewRef.current;
    if (!lay || !view) return;
    const [px, py] = localPoint(ev);
    const drag = dragRef.current;
    if (drag) {
      const dx = px - drag.px;
      const dy = py - drag.py;
      if (Math.abs(px - drag.startPx) > 3 || Math.abs(py - drag.startPy) > 3) drag.moved = true;
      if (drag.moved) {
        drag.px = px;
        drag.py = py;
        setView(panBy(view, geomRef.current, dx, dy));
      }
      return;
    }
    const hit = pickAt(lay, view, geomRef.current, xFor(lay).x, px, py);
    const next = hit ? hit.index : -1;
    if (next !== hoverRef.current) {
      hoverRef.current = next;
      scheduleDraw();
    }
  };

  const onPointerUp = (ev) => {
    const drag = dragRef.current;
    dragRef.current = null;
    canvasRef.current?.releasePointerCapture?.(ev.pointerId);
    if (!drag || drag.moved) return;
    const lay = layoutRef.current;
    const view = viewRef.current;
    if (!lay || !view) return;
    const [px, py] = localPoint(ev);
    const hit = pickAt(lay, view, geomRef.current, xFor(lay).x, px, py);
    if (!hit) return;
    if (rerootMode) {
      try {
        const node = lay.refs[hit.index];
        treeRef.current.reroot(node);
        // Rerooting renumbers every row, so a selection or colouring made
        // against the old ordering would now point at unrelated samples.
        installTree(treeRef.current);
        setStatus("Rerooted. Selection and colours were cleared — the row order changed.");
      } catch (e) {
        setStatus(`Reroot failed: ${e && e.message ? e.message : e}`);
      }
      return;
    }
    selectNode(hit.index);
  };

  // Bound by hand, NOT as an onWheel prop: React registers wheel listeners on
  // the root as passive, so preventDefault() there is ignored with a console
  // warning and the wheel scrolls the page instead of zooming the tree.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    function onWheel(ev) {
      const view = viewRef.current;
      if (!view) return;
      ev.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const px = ev.clientX - rect.left;
      const py = ev.clientY - rect.top;
      const factor = Math.pow(1.0016, -ev.deltaY);
      setView(ev.shiftKey
        ? zoomCols(view, geomRef.current, factor, px)
        : zoomRows(view, geomRef.current, factor, py));
    }
    canvas.addEventListener("wheel", onWheel, { passive: false });
    return () => canvas.removeEventListener("wheel", onWheel);
  }, [setView]);

  // ---- zoom controls ----------------------------------------------------

  const zoomV = (factor) => {
    const view = viewRef.current;
    if (view) setView(zoomRows(view, geomRef.current, factor, null));
  };
  const zoomH = (factor) => {
    const view = viewRef.current;
    if (view) setView(zoomCols(view, geomRef.current, factor, null));
  };
  const fit = () => {
    const lay = layoutRef.current;
    if (lay) setView(fitView(lay, geomRef.current, xFor(lay).max));
  };

  useEffect(() => {
    function onKey(ev) {
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      const tag = ev.target && ev.target.tagName ? ev.target.tagName.toLowerCase() : "";
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      if (ev.key === "+" || ev.key === "=") { ev.preventDefault(); ev.shiftKey ? zoomH(ZOOM_STEP) : zoomV(ZOOM_STEP); }
      else if (ev.key === "-" || ev.key === "_") { ev.preventDefault(); ev.shiftKey ? zoomH(1 / ZOOM_STEP) : zoomV(1 / ZOOM_STEP); }
      else if (ev.key === "0") { ev.preventDefault(); fit(); }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ---- overview navigation ---------------------------------------------

  const overviewJump = (ev) => {
    const lay = layoutRef.current;
    const view = viewRef.current;
    if (!lay || !view) return;
    const rect = overviewRef.current.getBoundingClientRect();
    const frac = (ev.clientY - rect.top) / (rect.height || 1);
    setView(centreRow(view, geomRef.current, frac * lay.nLeaves));
  };

  // ---- search -----------------------------------------------------------

  // Searching MOVES THE VIEW. Marking the hit was never the missing part — on a
  // tree fitted to the window the mark is a fraction of a pixel tall, so the
  // only way to answer "where is it" is to go there.
  const goToHit = useCallback((rows, idx) => {
    const lay = layoutRef.current;
    const view = viewRef.current;
    if (!lay || !view || !rows.length) return;
    const row = rows[((idx % rows.length) + rows.length) % rows.length];
    setView(revealRows(view, lay, geomRef.current, [row], { rowH: REVEAL_ROW_H, context: 8 }));
  }, [setView]);

  // The other spelling of whatever is in the search box, from the reference's
  // metadata. Fetched only when the term as typed matches no tip: the common
  // case costs nothing, and a term that already found something does not need
  // a second opinion.
  const [searchAlso, setSearchAlso] = useState([]);
  useEffect(() => {
    const lay = layoutRef.current;
    const term = searchTerm.trim();
    if (!lay || !project || term.length < 3 || term.includes(",")) { setSearchAlso([]); return undefined; }
    if (searchRows(lay, term, displayName).length) { setSearchAlso([]); return undefined; }
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const res = await fetch(
          `${API_BASE}/api/projects/${encodeURIComponent(project)}/resolve-names`,
          { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ names: [term] }) });
        if (!res.ok || cancelled) return;
        const data = await res.json();
        if (!cancelled) setSearchAlso((data.counterparts || {})[term] || []);
      } catch { if (!cancelled) setSearchAlso([]); }
    }, 350);
    return () => { cancelled = true; clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchTerm, layout, displayName, project]);

  useEffect(() => {
    const lay = layoutRef.current;
    if (!lay) return;
    const rows = searchRows(lay, searchTerm, displayName, searchAlso);
    setHits(rows);
    setHitAt(0);
    if (rows.length && fitHoldRef.current) {
      // Opened with fit=1: every hit is lit, the view stays on the whole
      // tree, through every re-layout the load triggers. The first search
      // the user types ends the hold and zooms as before.
      scheduleDraw();
    } else if (rows.length) goToHit(rows, 0);
    else scheduleDraw();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchTerm, layout, displayName, searchAlso]);

  const stepHit = (delta) => {
    if (!hits.length) return;
    const next = ((hitAt + delta) % hits.length + hits.length) % hits.length;
    setHitAt(next);
    goToHit(hits, next);
  };

  // ---- colour groups ----------------------------------------------------

  const colourSelection = () => {
    const lay = layoutRef.current;
    if (!lay || !selection) return;
    if (!colourMaskRef.current) {
      colourMaskRef.current = new Int8Array(lay.n).fill(-1);
    }
    const idx = groups.length % PALETTE.length;
    const mask = colourMaskRef.current;
    const stack = [selection.index];
    while (stack.length) {
      const i = stack.pop();
      mask[i] = idx;
      for (let c = lay.childStart[i]; c < lay.childStart[i + 1]; c++) stack.push(lay.childIdx[c]);
    }
    setGroups(groups.concat([{
      colour: PALETTE[idx],
      range: selection.range,
      n: selection.tips.length,
    }]));
  };

  const clearColours = () => {
    colourMaskRef.current = null;
    setGroups([]);
  };

  // ---- root controls ----------------------------------------------------

  function midpointRoot() {
    if (!treeRef.current) return;
    try {
      const mid = computeMidpoint(treeRef.current);
      if (mid && mid.location) {
        treeRef.current.reroot(mid.location, mid.breakpoint || 0);
        installTree(treeRef.current);
      } else {
        setStatus("Midpoint not computable on this tree.");
      }
    } catch (err) {
      setStatus(`Midpoint failed: ${err && err.message ? err.message : err}`);
    }
  }

  function resetRoot() {
    if (!originalNewickRef.current) return;
    try {
      const tree = new phylotree(originalNewickRef.current);
      if (tree.nodes && tree.nodes.data && tree.nodes.data.name === "root") {
        tree.nodes.data.name = "";
      }
      installTree(tree);
      setStatus("");
    } catch (err) {
      setStatus(`Reset failed: ${err && err.message ? err.message : err}`);
    }
  }

  function downloadTre() {
    if (!project || !path) return;
    const url = `${API_BASE}/api/projects/${encodeURIComponent(project)}/download-file?path=${encodeURIComponent(path)}`;
    const a = document.createElement("a");
    a.href = url;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  }

  async function openSnpTable() {
    if (!selection || !tableChoice || opening) return;
    const win = window.open("", "_blank");
    setOpening(true);
    setStatus("");
    try {
      const res = await fetch(
        `${API_BASE}/api/projects/${encodeURIComponent(project)}/snp-selection`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ samples: selection.tips, source: path }),
        }
      );
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const body = await res.json();
          if (body && body.detail) detail = body.detail;
        } catch { /* not JSON — the status is all there is */ }
        throw new Error(detail);
      }
      const data = await res.json();
      const url = `${API_BASE}/api/projects/${encodeURIComponent(project)}/preview-xlsx?path=${encodeURIComponent(tableChoice)}&selection=${encodeURIComponent(data.token)}`;
      if (win) win.location = url;
      else {
        setStatus("Your browser blocked the new tab. Allow pop-ups for this "
                  + "site, then press the button again.");
      }
    } catch (err) {
      if (win) win.close();
      setStatus(`Could not open the filtered table: ${err && err.message ? err.message : err}`);
    } finally {
      setOpening(false);
    }
  }

  const filename = path ? path.split("/").pop() : "";
  const nLeaves = layout ? layout.nLeaves : 0;

  // Support values exist on a vSNP3 tree only when Step 2 ran RAxML's bootstrap
  // analysis, which is off by default because it is the expensive part of the
  // run. Left as a live checkbox, the control ticked and drew nothing, and the
  // viewer took the blame for a number that was never computed. So: disabled
  // when the tree has no internal labels, and the tooltip says how to get them.
  const bootstrapAvailable = !!layout && layout.nInternalLabels > 0;
  const bootstrapIsNumeric = !!layout && layout.nNumericInternalLabels > 0;
  // The SNP axis needs the alignment behind the tree; without it the option is
  // dimmed and says why, rather than offering a conversion it cannot make.
  const snpScaleAvailable = snpsPerUnit > 0 && !cladogram;
  const scaleTitle = cladogram
    ? "Topology mode draws no branch lengths, so there is no scale to convert. "
      + "Untick Topology to choose a unit."
    : snpsPerUnit > 0
      ? `Which unit the ruler across the top is labelled in. RAxML gives branch `
        + `lengths as substitutions per site of the SNP alignment; `
        + `${snpAlignment || "this tree's alignment"} is `
        + `${snpsPerUnit.toLocaleString()} positions wide, so "SNPs" multiplies `
        + `the labels by that and reads the same branches as SNP counts. Only the `
        + `labels change — the tree is not redrawn. Read them as substitutions `
        + `inferred over that many positions rather than as counted differences: `
        + `RAxML's lengths are model-corrected, so a branch can measure slightly `
        + `more than the SNPs you would count between two samples by hand.`
      : `The ruler can only be labelled in substitutions per site here, because `
        + `${snpScaleWhy || "the alignment length is unknown"}.`;
  const bootstrapTitle = bootstrapAvailable
    ? (bootstrapIsNumeric
        ? `Show the support value on each internal node (${layout.nNumericInternalLabels} of `
          + `${layout.nInternalLabels} labelled nodes are numeric). Needs room: `
          + "zoom the rows in if nothing appears."
        : "This tree's internal nodes carry labels, but they are not numbers — so "
          + "they are annotations of some kind rather than bootstrap support. "
          + "Shown as they are written.")
    : "This tree carries no support values: its internal nodes have no labels at "
      + "all. RAxML only computes them when it is asked to bootstrap, which Step 2 "
      + "does not do by default. To get them, re-run Step 2 with Bootstrap "
      + "(replicates) set — 100 is the usual choice — and open the tree that run "
      + "writes. Expect the run to take substantially longer.";
  const nSamples = useMemo(() => {
    if (!layout) return 0;
    let c = 0;
    for (let r = 0; r < layout.nLeaves; r++) {
      const nm = layout.names[layout.leafRows[r]] || "";
      if (nm && nm.toLowerCase() !== "root") c++;
    }
    return c;
  }, [layout]);

  return (
    <div className="tree-page">
      <div className="tree-bar">
        <strong>Tree viewer</strong>
        <span className="tree-meta">
          {filename}{nLeaves ? ` · ${nLeaves.toLocaleString()} leaves` : ""}{project ? ` · ${project}` : ""}
        </span>
        <span style={{ flex: 1 }} />
        <div className="tree-search">
          <input
            placeholder="Find tip…"
            value={searchTerm}
            onChange={(e) => { fitHoldRef.current = false; setSearchTerm(e.target.value); }}
            onKeyDown={(e) => { if (e.key === "Enter") stepHit(e.shiftKey ? -1 : 1); }}
            title="Type part of a sample name. The view jumps to the match."
          />
          {searchTerm ? (
            hits.length ? (
              <>
                <span className="tree-hitcount">{hitAt + 1} of {hits.length}</span>
                <button onClick={() => stepHit(-1)} title="Previous match (Shift+Enter)">‹</button>
                <button onClick={() => stepHit(1)} title="Next match (Enter)">›</button>
              </>
            ) : <span className="tree-hitcount tree-nohit">no match</span>
          ) : null}
        </div>
        <label title="Draw branches by topology only, ignoring branch lengths. Useful when every branch is a fraction of a substitution long.">
          <input type="checkbox" checked={cladogram} onChange={(e) => setCladogram(e.target.checked)} /> Topology
        </label>
        <label title={scaleTitle}
               className={snpScaleAvailable ? undefined : "tree-opt-off"}>
          Scale
          <select value={snpScale ? "snp" : "subs"}
                  disabled={!snpScaleAvailable}
                  onChange={(e) => setSnpScale(e.target.value === "snp")}>
            <option value="subs">substitutions/site</option>
            <option value="snp">SNPs</option>
          </select>
        </label>
        <label><input type="checkbox" checked={stripSuffix} onChange={(e) => setStripSuffix(e.target.checked)} /> Strip <code>_zc.vcf</code></label>
        <label title={"Stack sibling clades by how many tips they hold, the way FigTree's "
                      + "Increasing / Decreasing Node Order does \u2014 same words, same result, so a "
                      + "tree ordered here matches the same setting in FigTree. The tree itself is unchanged "
                      + "— same topology, same branch lengths, same tips — only which "
                      + "clade is drawn above which, which is what makes a wide tree read as a "
                      + "ladder. Re-stacking clears the current selection, because a selection "
                      + "is a range of rows and the rows have moved."}>
          Node order
          <select value={ordering} onChange={(e) => setOrdering(e.target.value)}>
            <option value="file">as in file</option>
            <option value="increasing">increasing — large clades at the top (FigTree)</option>
            <option value="decreasing">decreasing — small clades at the top (FigTree)</option>
          </select>
        </label>
        <label title={bootstrapTitle}
               className={bootstrapAvailable ? undefined : "tree-opt-off"}>
          <input type="checkbox" checked={showBootstrap && bootstrapAvailable}
                 disabled={!bootstrapAvailable}
                 onChange={(e) => setShowBootstrap(e.target.checked)} /> Bootstrap
          {layout && !bootstrapAvailable ? <span className="tree-dim"> (not in this tree)</span> : null}
        </label>
        <label title={tables.length ? "While this is on, a branch click reroots the tree instead of selecting a clade." : ""}>
          <input type="checkbox" checked={rerootMode} onChange={(e) => setRerootMode(e.target.checked)} /> Reroot mode
        </label>
        <button onClick={midpointRoot}>Midpoint</button>
        <button onClick={resetRoot}>Reset</button>
        <button onClick={downloadTre}>Download .tre</button>
        {status ? (
          <span className="tree-status">
            {status}
            {/* Only while it is still working — a finished/failed status is
                not a wait, and a counter beside it would just be noise. */}
            {status.endsWith("…") ? <> <Elapsed /></> : null}
          </span>
        ) : null}
      </div>

      {tables.length > 0 ? (
        <div className="tree-clade-bar">
          {selection ? (
            <>
              <strong>Clade: {selection.tips.length} sample{selection.tips.length === 1 ? "" : "s"}</strong>
              {nSamples && selection.tips.length >= nSamples
                ? <span className="tree-dim">(the whole tree)</span> : null}
              {/* Always offered, never conditional on "is it visible": the
                  answer would be computed from a ref during render and go
                  stale the moment the user pans, leaving a button that lies. */}
              <button className="tree-linky" onClick={() => {
                const lay = layoutRef.current;
                setView(revealRows(viewRef.current, lay, geomRef.current,
                                   selection.range, { rowH: REVEAL_ROW_H, context: 4 }));
              }} title="Scroll and zoom to the selected clade.">Show it</button>
              {rerootMode ? <span className="tree-warn">Reroot mode is on — a branch click reroots.</span> : null}
              <select value={tableChoice} onChange={(e) => setTableChoice(e.target.value)} style={{ maxWidth: 340 }}>
                {tables.map((t) => (
                  <option key={t.path} value={t.path}>
                    {t.name}{t.rows && t.cols ? ` (${t.rows.toLocaleString()} × ${t.cols.toLocaleString()})` : ""}
                  </option>
                ))}
              </select>
              <button onClick={openSnpTable} disabled={opening}
                      title="Open this SNP table showing only the selected clade's samples and their SNP positions.">
                {opening ? "Opening…" : "Open SNP table for clade"}
              </button>
              <button onClick={colourSelection} title="Keep this clade marked in a colour, so it stays visible after you select something else.">Colour it</button>
              <button onClick={clearSelection}>Clear</button>
            </>
          ) : (
            <span className="tree-hint">
              {rerootMode ? (
                <><strong>Reroot mode is on.</strong> A branch click reroots the tree. Untick it to select clades.</>
              ) : (
                <><strong>Select a clade:</strong> click any branch or node. This group's SNP table
                  can then be opened for those samples alone, showing only the positions where they differ.</>
              )}
            </span>
          )}
          {groups.length ? (
            <span className="tree-groups">
              {groups.map((g, i) => (
                <span key={i} className="tree-chip" style={{ borderColor: g.colour, color: g.colour }}>
                  {g.n}
                </span>
              ))}
              <button className="tree-linky" onClick={clearColours}>clear colours</button>
            </span>
          ) : null}
        </div>
      ) : null}

      <div className="tree-body" ref={wrapRef}>
        <canvas
          ref={canvasRef}
          className={rerootMode ? "tree-canvas tree-reroot" : "tree-canvas"}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
          onPointerLeave={() => { if (hoverRef.current !== -1) { hoverRef.current = -1; scheduleDraw(); } }}
        />
        <canvas
          ref={overviewRef}
          className="tree-overview"
          title="The whole tree. The box is what you are looking at; click to jump."
          onPointerDown={overviewJump}
          onPointerMove={(e) => { if (e.buttons === 1) overviewJump(e); }}
        />
        <div className="tree-zoom">
          <span className="tree-zoom-tag" title="Vertical zoom: how far apart the tips are drawn">rows</span>
          <button onClick={() => zoomV(ZOOM_STEP)} title="Spread the tips apart (keyboard: +)">+</button>
          <button onClick={() => zoomV(1 / ZOOM_STEP)} title="Pack the tips closer (keyboard: −)">−</button>
          <span className="tree-zoom-tag" title="Horizontal zoom: the branch-length axis">width</span>
          <button onClick={() => zoomH(ZOOM_STEP)} title="Stretch the branch axis (keyboard: Shift +)">+</button>
          <button onClick={() => zoomH(1 / ZOOM_STEP)} title="Compress the branch axis (keyboard: Shift −)">−</button>
          <button className="tree-zoom-fit" onClick={fit} title="Back to the whole tree (keyboard: 0)">Fit</button>
        </div>
      </div>

      {/* Under the tree, not over it. This sat on the canvas at bottom left,
          which is exactly where a tip whose branch is short has its name
          drawn — on an FMD VP1 tree the project's own samples sit nearest the
          root, so the one readout covered the only names the reader came for
          (SciComp, 23 December 2026). A strip costs a line of height and can
          never hide a tip. */}
      <div className="tree-readout">
        {nLeaves ? (
          <>
            {Math.round(readout.rows).toLocaleString()} of {nLeaves.toLocaleString()} tips shown
            {readout.labels ? "" : " · zoom in for names"}
            {showBootstrap && bootstrapAvailable && !readout.internal
              ? " · zoom in for support values" : ""}
            {snpUnit > 1
              ? ` · axis in SNPs (× ${snpUnit.toLocaleString()} positions)` : ""}
          </>
        ) : null}
      </div>
    </div>
  );
}
