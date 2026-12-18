// The roadmap map: four zoom levels over data.json, drawn with the web UI's own components.
// 1 Map (#map): the summary and the waves on a timeline. 2 Wave (#wave/W3): the wave's issues as
// Work map cards in pipeline columns. 3 Issue (#issue/640): the wave with the issue's panel open.
// 4 Server (#server): what the cloud autodev shows in its public comments.
// Every text from the data is set with textContent, and a link is followed only to this page's
// own hashes or to github.com, so nothing the data holds can run here.
"use strict";
(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const THEME_KEY = "agents-core.theme";
  const REFRESH_MS = 5 * 60 * 1000;
  const STALE_MINUTES = 90;
  const GITHUB = "https://github.com/";
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  // Each map stage drawn as one of the Work map's statuses (its section 7 forms), in a category of
  // the summary's tiles, and in a column of the wave board.
  const STAGES = {
    queued: { word: "queued", status: "planned", cat: "waiting", col: "queued" },
    ready: { word: "queued", status: "planned", mark: "ready", cat: "ready", col: "ready" },
    next: { word: "queued", status: "planned", mark: "next", cat: "ready", col: "ready" },
    in_progress: { word: "in work", status: "prepared", cat: "running", col: "work" },
    in_review: { word: "in review", status: "validated", cat: "review", col: "review" },
    waiting_for_owner: { word: "in review", status: "validated", you: true, cat: "you", col: "you" },
    in_dev: { word: "in dev", status: "accepted", cat: "dev", col: "dev" },
    done: { word: "done", status: "verified", cat: "done", col: "done" },
    dropped: { word: "dropped", status: "superseded", cat: "aside", col: "dropped" },
    blocked: { word: "blocked", status: "blocked", cat: "blocked", col: "blocked" },
  };
  const STAGE_WORDS = { queued: "queued", ready: "ready", next: "next", in_progress: "in work", in_review: "in review",
    waiting_for_owner: "waiting for you", in_dev: "in dev", done: "done", dropped: "dropped", blocked: "blocked" };
  const STATUS_ICON = { planned: null, prepared: "dot", validated: "check", accepted: "check", verified: "check",
    superseded: "replaced", blocked: "slash" };
  // The board's columns, left to right in the order work moves; the last two only when they hold a card.
  const COLUMNS = [["queued", "Queued"], ["ready", "Ready/Next"], ["work", "In work"], ["review", "In review"],
    ["you", "Waiting for you"], ["dev", "In dev"], ["done", "Done"], ["blocked", "Blocked", true],
    ["dropped", "Dropped", true]];
  // The tiles: [category, words, the status whose disc it borrows, the stages it counts].
  const CATEGORIES = [["you", "waiting for you", "validated", ["waiting_for_owner"]],
    ["running", "in work", "prepared", ["in_progress"]], ["review", "in review", "validated", ["in_review"]],
    ["ready", "ready or next", "planned", ["ready", "next"]], ["waiting", "queued", "planned", ["queued"]],
    ["dev", "in dev", "accepted", ["in_dev"]], ["done", "done", "verified", ["done"]],
    ["blocked", "blocked", "blocked", ["blocked"]], ["aside", "dropped", "superseded", ["dropped"]]];
  const PIPELINE = [["queued", "Queued", "in a wave; nothing started"],
    ["ready", "Ready or next", "labelled autodev:ready or autodev:next"],
    ["in_progress", "In work", "a draft pull request, or autodev:in-progress"],
    ["in_review", "In review", "a pull request is open for review"],
    ["waiting_for_owner", "Waiting for you", "the pipeline's review of the pull request is complete"],
    ["in_dev", "In dev", "merged into dev; open until a promotion to main or the owner closes it"],
    ["done", "Done", "closed"]];
  const SERVER_STEPS = [["gate", "Gate", "the usage gate decides whether a run may start"],
    ["selection", "Selection", "open issues are scored and one is taken"],
    ["implementation", "Implementation", "the selected issue is worked on in a cloud session"],
    ["review", "Review rounds", "bots and reviewers, one round per pushed head"],
    ["state", "State", "the review is complete: the pull request waits for the owner"],
    ["close_report", "Close report", "an issue that records what a run closed"]];

  const app = { data: null, route: null, filter: null, lastWave: "W0" };
  const $ = (id) => document.getElementById(id);

  // --- building blocks ----------------------------------------------------------------------------

  function el(tag, parent, text, className) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    if (parent) parent.appendChild(element);
    return element;
  }

  function svgEl(tag, parent, attrs) {
    const element = document.createElementNS(SVG_NS, tag);
    for (const [name, value] of Object.entries(attrs || {})) element.setAttribute(name, String(value));
    if (parent) parent.appendChild(element);
    return element;
  }

  function icon(name, parent, extra) {
    const svg = svgEl("svg", parent, { class: ("wm-i " + (extra || "")).trim(), viewBox: "0 0 16 16",
      "aria-hidden": "true", focusable: "false" });
    svgEl("use", svg, { href: "#wm-i-" + name });
    return svg;
  }

  function disc(status, parent) {
    const span = el("span", parent, null, "wm-disc");
    if (STATUS_ICON[status]) icon(STATUS_ICON[status], span);
    return span;
  }

  function safeHref(href) {
    return typeof href === "string" && (/^#[\w/-]*$/.test(href) || href.startsWith(GITHUB)) ? href : null;
  }

  // A link when the target is this page or github.com; plain text otherwise. A github.com
  // link opens in a new tab: GitHub refuses to load inside a frame, such as the one on
  // agents-core.ai, and the map stays where the reader left it.
  function link(parent, href, text, className) {
    const safe = safeHref(href);
    const element = el(safe ? "a" : "span", parent, text, className);
    if (safe) {
      element.href = safe;
      if (safe.startsWith(GITHUB)) {
        element.target = "_blank";
        element.rel = "noopener noreferrer";
      }
    }
    return element;
  }

  function text(parent, value) {
    parent.appendChild(document.createTextNode(String(value)));
  }

  function ymd(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(value || "");
    return match ? [Number(match[1]), Number(match[2]), Number(match[3])] : null;
  }

  function shortDate(value) {
    const day = ymd(value);
    return day ? `${MONTHS[day[1] - 1]} ${day[2]}` : "";
  }

  function stamp(value) {
    const moment = Date.parse(value || "");
    if (Number.isNaN(moment)) return "";
    return new Date(moment).toISOString().slice(0, 16).replace("T", " ") + " UTC";
  }

  // The branch and commit the site was built from (data.built_from), as "built from dev at 1a777d7";
  // empty when the build could not read them. The patterns are BRANCH_NAME and COMMIT_ID of
  // scripts/roadmap_map.py: a branch they do not allow is left out, as the script leaves it out.
  function builtFrom(data) {
    const built = data.built_from;
    if (!built || typeof built.commit !== "string" || !/^[0-9a-f]{40}(?:[0-9a-f]{24})?$/.test(built.commit)) return "";
    const commit = built.commit.slice(0, 7);
    const named = typeof built.branch === "string" && /^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$/.test(built.branch);
    return named ? `built from ${built.branch} at ${commit}` : `built from commit ${commit}`;
  }

  function ago(value) {
    const moment = Date.parse(value || "");
    if (Number.isNaN(moment)) return "";
    const minutes = Math.max(0, Math.round((Date.now() - moment) / 60000));
    if (minutes < 60) return `${minutes} min ago`;
    if (minutes < 48 * 60) return `${Math.round(minutes / 60)} h ago`;
    return `${Math.round(minutes / 1440)} d ago`;
  }

  function plural(count, word) {
    return `${count} ${word}${count === 1 ? "" : "s"}`;
  }

  // --- data access ----------------------------------------------------------------------------------

  function issueOf(number) {
    const data = app.data;
    return data.issues[String(number)] || data.unplaced.find((item) => item.number === Number(number)) || null;
  }

  function waveOf(id) {
    return app.data.waves.find((wave) => wave.id === id) || null;
  }

  function numbersOf(waveId) {
    if (waveId === "unplaced") return app.data.unplaced.map((item) => item.number);
    const wave = waveOf(waveId);
    return wave ? wave.issues : [];
  }

  function emptyCounts() {
    return Object.fromEntries(Object.keys(STAGES).map((stage) => [stage, 0]));
  }

  function countsOf(numbers) {
    const counts = emptyCounts();
    for (const number of numbers) {
      const issue = issueOf(number);
      if (issue && counts[issue.stage] !== undefined) counts[issue.stage] += 1;
    }
    return counts;
  }

  function sum(counts) {
    return Object.values(counts).reduce((total, count) => total + count, 0);
  }

  // --- the stacked bar, as the Work map draws it --------------------------------------------------

  function barParts(counts) {
    return [["wm-bar-verified", counts.done], ["wm-bar-done", counts.in_dev],
      ["wm-bar-run", counts.in_progress + counts.in_review], ["wm-bar-attn", counts.waiting_for_owner],
      ["wm-bar-ready", counts.ready + counts.next], ["wm-bar-idle", counts.queued], ["wm-bar-aside", counts.blocked],
      ["wm-bar-dropped", counts.dropped]];
  }

  function barLabel(counts) {
    return Object.keys(STAGES).filter((stage) => counts[stage]).map((stage) => `${counts[stage]} ${STAGE_WORDS[stage]}`)
      .join(", ") || "no issues";
  }

  // A stacked bar as SVG rects, segments a hairline apart. parts: [[class, count], ...].
  function wmBar(svg, parts, label) {
    svg.replaceChildren();
    const total = parts.reduce((all, [, count]) => all + count, 0) || 1;
    const shown = parts.filter(([, count]) => count);
    const room = 100 - 1.2 * Math.max(0, shown.length - 1);
    let x = 0;
    for (const [className, count] of shown) {
      const width = room * count / total;
      svgEl("rect", svg, { class: className, x: x.toFixed(2), y: 0, width: width.toFixed(2), height: 8 });
      x += width + 1.2;
    }
    svg.setAttribute("aria-label", label);
    return svg;
  }

  // --- the summary card ---------------------------------------------------------------------------

  function renderSummary(options) {
    const crumbs = $("rm-crumbs");
    crumbs.replaceChildren();
    crumbs.hidden = !options.crumbs;
    for (const [index, [href, words]] of (options.crumbs || []).entries()) {
      if (index) el("span", crumbs, "›").setAttribute("aria-hidden", "true");
      link(crumbs, href, words);
    }
    $("wm-title").textContent = options.title;
    const flag = $("wm-flag");
    flag.hidden = !options.flag;
    flag.textContent = options.flag || "";
    flag.dataset.flag = options.flagClosed ? "closed" : "open";
    const ids = $("wm-ids");
    ids.textContent = options.ids || "";
    ids.title = options.ids || "";
    const step = $("rm-step");
    step.replaceChildren();
    step.hidden = !options.step || !options.step.length;
    for (const [href, words, label] of options.step || []) link(step, href, words).setAttribute("aria-label", label);

    const counts = options.counts;
    const total = sum(counts);
    wmBar($("wm-progress"), barParts(counts), barLabel(counts));
    const progress = $("wm-progress-text");
    progress.replaceChildren();
    el("b", progress, String(counts.done));
    text(progress, ` of ${total} done`);
    if (counts.in_dev) text(progress, ` · ${counts.in_dev} in dev`);
    const tiles = $("wm-tiles");
    tiles.replaceChildren();
    tiles.setAttribute("aria-label", options.filterable ? "Dim all but one stage" : "Stages");
    if (app.filter && !CATEGORIES.some(([cat, , , stages]) => cat === app.filter && stages.some((s) => counts[s]))) {
      app.filter = null;
    }
    for (const [category, words, face, stages] of CATEGORIES) {
      const count = stages.reduce((all, stage) => all + counts[stage], 0);
      if (!count) continue;
      const tile = el(options.filterable ? "button" : "span", tiles, null, "wm-tile");
      tile.dataset.cat = category;
      tile.dataset.status = face;
      disc(face, tile);
      el("b", tile, String(count));
      text(tile, " " + words);
      if (!options.filterable) continue;
      tile.type = "button";
      tile.title = `Show the issues ${words} and dim the others`;
      tile.setAttribute("aria-pressed", String(app.filter === category));
      tile.addEventListener("click", () => {
        app.filter = app.filter === category ? null : category;
        for (const other of tiles.children) other.setAttribute("aria-pressed", String(other.dataset.cat === app.filter));
        applyFilter();
      });
    }
    const lists = $("wm-lists");
    lists.replaceChildren();
    lists.hidden = !options.lists;
    for (const [key, label, numbers, pulls] of options.lists || []) renderSlot(lists, key, label, numbers, pulls || []);
  }

  // A slot of the summary: a label and the issues it names, each a chip that opens the issue, then the
  // pull requests it names, each a chip that opens the pull request on GitHub.
  function renderSlot(parent, key, label, numbers, pulls) {
    const list = el("div", parent, null, "wm-list");
    list.dataset.list = key;
    const head = el("span", list, null, "wm-list-label");
    if (key === "run" && numbers.length) el("span", head, null, "wm-pulse").setAttribute("aria-hidden", "true");
    text(head, label);
    if (!numbers.length && !pulls.length) {
      el("span", list, "none", "wm-list-none");
      return;
    }
    for (const number of numbers.slice(0, 4)) {
      const issue = issueOf(number);
      if (!issue) continue;
      const chip = link(list, `#issue/${issue.number}`, null, "wm-jump");
      chip.dataset.status = STAGES[issue.stage].status;
      chip.title = `#${issue.number} — ${issue.title} (${STAGE_WORDS[issue.stage]})`;
      disc(STAGES[issue.stage].status, chip);
      el("span", chip, `#${issue.number}`);
    }
    if (numbers.length > 4) el("span", list, `and ${numbers.length - 4} more`, "wm-list-more");
    const status = STAGES.waiting_for_owner.status;
    for (const pull of pulls) {
      const chip = link(list, pull.url, null, "wm-jump");
      chip.dataset.status = status;
      chip.title = `Pull request #${pull.number} — ${pull.title} (${pull.why})`;
      disc(status, chip);
      el("span", chip, `PR #${pull.number}`);
    }
  }

  // pulls: the open pull requests into dev that no issue on the map names and that wait only for the
  // owner's merge (data.owner_pulls); Waiting for you shows them after its issues.
  function slots(numbers, pulls) {
    const by = (stages) => numbers.filter((number) => stages.includes((issueOf(number) || {}).stage));
    return [["you", "Waiting for you", by(["waiting_for_owner"]), Array.isArray(pulls) ? pulls : []],
      ["run", "In work", by(["in_progress", "in_review"])], ["next", "Next", by(["next", "ready"])],
      ["attn", "Blocked", by(["blocked"])]];
  }

  function applyFilter() {
    const stage = document.querySelector(".rm-board .wm-stage");
    if (!stage) return;
    if (app.filter) stage.dataset.filter = app.filter;
    else delete stage.dataset.filter;
  }

  // --- 1. the map ---------------------------------------------------------------------------------

  // Months from the first wave's to the last wave's, each an equal share of the axis, so the month
  // labels (a CSS grid of equal columns) and the bars (SVG at month-proportional x) line up.
  function timeScale(waves) {
    const starts = waves.map((wave) => ymd(wave.start)).filter(Boolean);
    const ends = waves.map((wave) => ymd(wave.end)).filter(Boolean);
    const index = (day) => day[0] * 12 + day[1] - 1;
    const first = Math.min(...starts.map(index));
    const months = Math.max(...ends.map(index)) - first + 1;
    const x = (day, inclusive) => {
      const length = new Date(Date.UTC(day[0], day[1], 0)).getUTCDate();
      const share = (index(day) - first + (day[2] - 1 + (inclusive ? 1 : 0)) / length) / months;
      return Math.max(0, Math.min(1, share)) * 1000;
    };
    return { first, months, x };
  }

  function todayYmd() {
    const now = new Date();
    return [now.getFullYear(), now.getMonth() + 1, now.getDate()];
  }

  function track(parent, wave, scale, today) {
    const svg = svgEl("svg", parent, { class: "rm-track", viewBox: "0 0 1000 20", preserveAspectRatio: "none",
      "aria-hidden": "true", focusable: "false" });
    for (let month = 1; month < scale.months; month += 1) {
      const x = (month / scale.months * 1000).toFixed(2);
      svgEl("line", svg, { class: "rm-grid", x1: x, x2: x, y1: 0, y2: 20 });
    }
    const start = ymd(wave.start), end = ymd(wave.end);
    if (start && end) {
      const x0 = scale.x(start, false), x1 = scale.x(end, true), width = Math.max(1, x1 - x0);
      if (wave.remainder) {
        svgEl("rect", svg, { class: "rm-capacity", x: x0.toFixed(2), y: 4, width: width.toFixed(2), height: 12 });
      } else {
        svgEl("rect", svg, { class: "rm-span", x: x0.toFixed(2), y: 4, width: width.toFixed(2), height: 12 });
        const total = wave.issues.length || 1;
        let x = x0;
        for (const [className, count] of barParts(wave.counts)) {
          if (!count) continue;
          const part = width * count / total;
          svgEl("rect", svg, { class: className, x: x.toFixed(2), y: 4, width: part.toFixed(2), height: 12 });
          x += part;
        }
      }
    }
    const index = today[0] * 12 + today[1] - 1 - scale.first;
    if (index >= 0 && index < scale.months) {
      const x = scale.x(today, false).toFixed(2);
      svgEl("line", svg, { class: "rm-today", x1: x, x2: x, y1: 0, y2: 20 });
    }
    return svg;
  }

  function renderMap(view) {
    const data = app.data;
    const roadmap = data.roadmap;
    const mapped = data.counts.mapped;
    const ids = [`snapshot ${roadmap.snapshot}`];
    if (roadmap.open_at_snapshot) ids.push(`${roadmap.open_at_snapshot} open then`);
    if (roadmap.rate_per_week) ids.push(`planned ${roadmap.rate_per_week} issues a week`);
    if (data.promotion) ids.push(`last release #${data.promotion.number} on ${(data.promotion.merged_at || "").slice(0, 10)}`);
    const built = builtFrom(data);
    if (built) ids.push(built);
    ids.push(`data ${stamp(data.generated_at)}`);
    const allNumbers = Object.keys(data.issues).map(Number);
    renderSummary({ title: roadmap.title, flag: data.mode === "fixture" ? "fixture" : "live",
      flagClosed: data.mode !== "fixture", ids: ids.join(" · "), counts: mapped,
      lists: slots(allNumbers.concat(data.unplaced.map((item) => item.number)), data.owner_pulls) });

    const scroll = el("div", view, null, "rm-scroll rm-view");
    if (data.mode === "fixture") {
      el("div", scroll, "Built offline from the test fixture: the stages, pull requests and autodev comments are " +
        "synthetic, and every mapped issue the fixture leaves out is shown as queued.", "notice");
    }
    const source = data.source || {};
    const cautions = (source.notes || []).slice();
    if ((source.truncated || []).length) {
      cautions.push(`These reads stopped at their page bound, so they may miss items: ${source.truncated.join(", ")}.`);
    }
    if (cautions.length) {
      const notice = el("div", scroll, null, "notice");
      for (const caution of cautions) el("div", notice, caution);
    }
    const panel = el("section", scroll, null, "rm-panel");
    panel.setAttribute("aria-labelledby", "rm-waves-title");
    el("h3", panel, "Waves", "wm-h").id = "rm-waves-title";
    const scale = timeScale(data.waves);
    const today = todayYmd();
    const list = el("ol", panel, null, "rm-timeline");
    const axisRow = el("li", list, null, "rm-row");
    axisRow.dataset.axis = "";
    el("span", axisRow, "Wave", "rm-label wm-quiet");
    const axis = el("div", axisRow, null, "rm-axis");
    axis.setAttribute("aria-hidden", "true");
    for (let month = 0; month < scale.months; month += 1) {
      const index = scale.first + month;
      const year = Math.floor(index / 12), number = index % 12;
      // January carries its year; every month's full name and year is its tooltip.
      const words = number === 0 ? `${MONTHS[number]} ’${String(year).slice(2)}` : MONTHS[number];
      const cell = el("span", axis, words, "rm-month");
      cell.title = `${MONTHS[number]} ${year}`;
      if (year === today[0] && number === today[1] - 1) cell.dataset.now = "";
    }
    for (const wave of data.waves) {
      const row = link(el("li", list), `#wave/${wave.id}`, null, "rm-row");
      const label = el("span", row, null, "rm-label");
      const name = el("span", label, null, "rm-name");
      el("b", name, wave.id);
      el("span", name, wave.title);
      el("span", name, wave.level, "chip");
      const sub = el("span", label, null, "rm-sub");
      el("span", sub, `${shortDate(wave.start)} – ${shortDate(wave.end)}`);
      if (wave.remainder) {
        el("span", sub, `${wave.planned} remainder capacity`);
      } else {
        const done = el("span", sub);
        el("b", done, String(wave.counts.done));
        text(done, ` of ${wave.issues.length} done`);
        const active = wave.counts.in_progress + wave.counts.in_review + wave.counts.waiting_for_owner;
        if (active) el("span", sub, `${active} in work`);
        if (wave.counts.in_dev) el("span", sub, `${wave.counts.in_dev} in dev`);
      }
      track(row, wave, scale, today);
      row.title = wave.remainder
        ? `${wave.id}: ${wave.planned} issues of capacity for what W1 to W5 carry over`
        : `${wave.id} ${wave.title}: ${barLabel(wave.counts)}`;
    }
    if (data.unplaced.length) {
      const row = link(el("li", list), "#wave/unplaced", null, "rm-row rm-unplaced");
      const label = el("span", row, null, "rm-label");
      const name = el("span", label, null, "rm-name");
      el("b", name, "—");
      el("span", name, "Unplaced");
      el("span", label, `${plural(data.unplaced.length, "open issue")} that no theme names`, "rm-sub");
      const bar = svgEl("svg", row, { class: "wm-progress", viewBox: "0 0 100 8", preserveAspectRatio: "none", role: "img" });
      wmBar(bar, barParts(data.counts.unplaced), barLabel(data.counts.unplaced));
      row.title = "Open issues filed after the map that no theme names: the next roadmap run places them";
    }
    const foot = el("div", panel, null, "rm-foot");
    el("span", foot, `Today, ${MONTHS[today[1] - 1]} ${today[2]}`, "rm-today-key");
    const legend = el("div", foot, null, "wm-lg");
    legend.setAttribute("aria-label", "Stages");
    for (const stage of Object.keys(STAGES)) {
      const item = el("span", legend, null, "wm-lg-item");
      item.dataset.status = STAGES[stage].status;
      disc(STAGES[stage].status, item);
      text(item, STAGE_WORDS[stage]);
    }
  }

  // --- 2 and 3. a wave's board and an issue's panel ----------------------------------------------

  function card(issue, current) {
    const stage = STAGES[issue.stage];
    const node = el("a", null, null, "wm-node");
    node.href = `#issue/${issue.number}`;
    Object.assign(node.dataset, { status: stage.status, cat: stage.cat, stage: issue.stage });
    if (stage.you) node.dataset.who = "you";
    if (current) node.setAttribute("aria-current", "true");
    node.title = `#${issue.number} — ${issue.title} (${STAGE_WORDS[issue.stage]})`;
    disc(stage.status, node);
    const main = el("span", node, null, "wm-main");
    const name = el("span", main, null, "wm-name");
    if (issue.lead) icon("goal", name, "wm-kind");
    el("span", name, `#${issue.number} ${issue.title}`, "wm-t");
    const meta = el("span", main, null, "wm-meta");
    meta.setAttribute("aria-hidden", "true");
    el("span", meta, stage.word, "wm-status");
    if (stage.you) el("span", meta, "you", "wm-you");
    if (stage.mark) el("span", meta, stage.mark, "wm-mark").dataset.mark = "ready";
    const pull = issue.prs.find((item) => item.link === "closes") || issue.prs[0];
    if (pull) el("span", meta, `#${pull.number}${pull.released ? " released" : ""}`, "wm-extra");
    if (issue.risks.length) {
      const risk = el("span", meta, null, "wm-risk");
      risk.dataset.risk = "critical";
      icon("risk2", risk);
    }
    const spoken = [`issue ${issue.number}`, issue.title, STAGE_WORDS[issue.stage]];
    if (issue.lead) spoken.push("lead issue of its wave");
    if (pull) spoken.push(`pull request ${pull.number}${pull.released ? ", released" : ""}`);
    if (issue.risks.length) spoken.push(`risk issue ${issue.risks.map((risk) => risk.number).join(", ")}`);
    el("span", node, spoken.join(", ") + ".", "wm-sr");
    return node;
  }

  function renderBoard(view, waveId, openNumber) {
    const data = app.data;
    const wave = waveId === "unplaced" ? null : waveOf(waveId);
    const numbers = numbersOf(waveId);
    const counts = waveId === "unplaced" ? data.counts.unplaced : wave.counts;
    const index = data.waves.findIndex((item) => item.id === waveId);
    const step = [];
    if (index > 0) step.push([`#wave/${data.waves[index - 1].id}`, `‹ ${data.waves[index - 1].id}`, "Previous wave"]);
    if (index >= 0 && index < data.waves.length - 1) {
      step.push([`#wave/${data.waves[index + 1].id}`, `${data.waves[index + 1].id} ›`, "Next wave"]);
    }
    const crumbs = [["#map", "Map"], [`#wave/${waveId}`, wave ? wave.id : "Unplaced"]];
    if (openNumber) crumbs.push([`#issue/${openNumber}`, `#${openNumber}`]);
    let ids;
    if (wave) {
      const parts = [`${wave.start} to ${wave.end}`, `${wave.planned} planned`];
      if (!wave.remainder) parts.push(`${wave.issues.length} mapped`);
      if (wave.carried) parts.push(`${wave.carried} to carry into W6`);
      if (wave.themes.length) parts.push(wave.themes.join(", "));
      ids = parts.join(" · ");
    } else {
      ids = "open issues filed after the map that no theme names; the next roadmap run places them";
    }
    renderSummary({ crumbs, title: wave ? `${wave.id} · ${wave.title}` : "Unplaced issues",
      flag: wave ? `level ${wave.level.toLowerCase()}` : null, ids, step, counts, filterable: !wave || !wave.remainder,
      lists: slots(numbers) });

    const body = el("div", view, null, "wm-body rm-board");
    body.dataset.panel = openNumber ? "open" : "closed";
    const wrap = el("div", body, null, "wm-canvas-wrap");
    const canvas = el("div", wrap, null, "wm-canvas");
    canvas.tabIndex = 0;
    canvas.setAttribute("role", "group");
    canvas.setAttribute("aria-label", wave ? `Issues of ${wave.id} by stage` : "Unplaced issues by stage");
    const stage = el("div", canvas, null, "wm-stage");
    stage.dataset.zoom = "100";
    if (wave && wave.remainder) {
      const note = el("div", canvas, null, "rm-capacity-note");
      el("strong", note, `${wave.id} has no issues of its own`);
      const carried = data.waves.filter((item) => item.carried).map((item) => `${item.carried} from ${item.id}`);
      text(note, `It is capacity for ${wave.planned} issues that the caps of earlier waves leave over` +
        (carried.length ? ` (${carried.join(", ")})` : "") + ". Which ones depends on what those waves close.");
      stage.hidden = true;
    } else {
      const columns = el("ol", stage, null, "rm-columns");
      const byColumn = new Map(COLUMNS.map(([key]) => [key, []]));
      for (const number of numbers) {
        const issue = issueOf(number);
        if (issue) byColumn.get(STAGES[issue.stage].col).push(issue);
      }
      for (const [key, words, optional] of COLUMNS) {
        const issues = byColumn.get(key);
        if (optional && !issues.length) continue;
        const column = el("li", columns, null, "rm-col");
        column.dataset.col = key;
        const head = el("h3", column, null, "wm-h");
        text(head, words + " ");
        el("b", head, String(issues.length));
        if (!issues.length) {
          el("p", column, "none", "rm-none");
          continue;
        }
        const cards = el("ul", column, null, "rm-cards");
        issues.sort((a, b) => Number(b.lead) - Number(a.lead) || a.number - b.number);
        for (const issue of issues) el("li", cards).appendChild(card(issue, issue.number === openNumber));
      }
    }
    applyFilter();
    if (openNumber) {
      renderPanel(body, issueOf(openNumber), waveId);
      const open = stage.querySelector('[aria-current="true"]');
      if (open && open.scrollIntoView) open.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  function section(parent, title) {
    const block = el("section", parent, null, "wm-sec");
    el("h4", block, title, "wm-h");
    return block;
  }

  function facts(parent, rows) {
    const list = el("dl", parent, null, "facts");
    for (const [term, value] of rows) {
      if (value === undefined || value === null || value === "") continue;
      el("dt", list, term);
      const cell = el("dd", list);
      if (value instanceof Node) cell.appendChild(value);
      else cell.textContent = String(value);
    }
    return list;
  }

  function autodevFacts(parent, state) {
    if (!state) return;
    if (state.unreadable) {
      el("div", parent, `The autodev state block is unreadable: ${state.error || "malformed"}.`, "notice error");
      facts(parent, [["Gate", state.gate], ["Kit", state.kit], ["When", stamp(state.when)]]);
      return;
    }
    facts(parent, [["Review", state.review_status], ["Rounds", state.rounds], ["Findings", state.findings],
      ["Head", state.head ? state.head.slice(0, 12) : ""], ["Next attempt", state.next_attempt], ["Gate", state.gate],
      ["Kit", state.kit], ["When", stamp(state.when)]]);
  }

  function renderPanel(body, issue, waveId) {
    if (!issue) return;
    const stage = STAGES[issue.stage];
    const aside = el("aside", body, null, "wm-detail");
    aside.setAttribute("aria-label", "Issue details");
    const article = el("article", aside, null, "wm-d");
    article.setAttribute("aria-labelledby", "wm-d-title");
    const head = el("div", article, null, "wm-d-head");
    const top = el("div", head, null, "wm-d-top");
    if (issue.lead) icon("goal", top, "wm-kind");
    el("span", top, issue.wave === "unplaced" ? "Unplaced issue" : `Issue of ${issue.wave}${issue.lead ? ", a lead issue" : ""}`);
    const close = link(top, `#wave/${waveId}`, null, "wm-close");
    close.setAttribute("aria-label", "Close the issue");
    close.title = "Back to the wave (Escape)";
    icon("cross", close);
    const title = el("h3", head, issue.title, "wm-d-title");
    title.id = "wm-d-title";
    const id = el("div", head, null, "wm-d-id");
    link(id, issue.url, `#${issue.number}`);
    text(id, ` · ${issue.state}${issue.state_reason ? ` (${issue.state_reason})` : ""}`);
    if (issue.created_at) text(id, ` · opened ${issue.created_at.slice(0, 10)}`);
    const state = el("div", head, null, "wm-d-state");
    const chip = el("span", state, null, "wm-chip");
    chip.dataset.status = stage.status;
    disc(stage.status, chip);
    text(chip, STAGE_WORDS[issue.stage]);
    if (stage.you) el("span", state, "you", "wm-you");
    for (const risk of issue.risks) {
      const tag = link(state, risk.url, null, "wm-risk-tag");
      tag.dataset.risk = "critical";
      icon("risk2", tag);
      text(tag, `risk #${risk.number}`);
      tag.title = risk.title;
    }

    const rule = section(article, "Stage");
    el("p", rule, `Rule ${issue.rule.n} of 10: ${issue.rule.text}.`);
    el("p", rule, "The first rule that matches decides; the roadmap map's reference lists all ten.", "wm-quiet");

    const pipeline = section(article, "Pipeline");
    const steps = el("ol", pipeline, null, "diagram");
    PIPELINE.forEach(([key, words, meaning], index) => {
      if (index) el("li", steps, "↓", "arrow").setAttribute("aria-hidden", "true");
      const item = el("li", steps, null, "step");
      const lit = key === issue.stage || (key === "ready" && issue.stage === "next");
      if (lit) {
        item.classList.add("lit");
        item.setAttribute("aria-current", "step");
      }
      el("strong", item, key === "ready" && issue.stage === "next" ? "Next" : words);
      el("span", item, meaning);
    });
    if (issue.stage === "blocked" || issue.stage === "dropped") {
      el("p", pipeline, issue.stage === "blocked" ? "Off the pipeline: labelled autodev:blocked." :
        "Off the pipeline: closed as not planned.", "wm-quiet");
    }

    const pulls = section(article, "Pull requests");
    if (!issue.prs.length) {
      el("p", pulls, "No pull request open since the snapshot or closed since then names it.", "wm-quiet");
    }
    const list = el("ul", pulls, null, "rm-list");
    for (const pull of issue.prs) {
      const item = el("li", list);
      link(item, pull.url, `#${pull.number}`);
      el("span", item, pull.link === "closes" ? "closes it" : "part of it", "chip");
      const words = pull.state === "merged" ? `merged ${(pull.merged_at || "").slice(0, 10)}`
        : pull.state === "open" && pull.draft ? "draft" : pull.state;
      el("span", item, words, "chip");
      if (pull.released) el("span", item, "released", "chip");
      if (pull.owner_review) el("span", item, "waiting for you", "chip warn");
      el("small", item, pull.title);
      if (pull.autodev) autodevFacts(pulls, pull.autodev);
      else if (pull.headline) el("p", pulls, `Autodev: ${pull.headline}.`, "wm-quiet");
    }
    if (issue.prs.some((pull) => pull.link === "part_of")) {
      el("p", pulls, "A \"Part of\" link is shown but never makes an issue in dev.", "wm-quiet");
    }

    const autodev = section(article, "Autodev");
    if (issue.close_report) {
      const report = el("p", autodev);
      text(report, "Close report ");
      link(report, issue.close_report.url, `#${issue.close_report.number}`);
      text(report, ` (${(issue.close_report.created_at || "").slice(0, 10)})`);
    }
    for (const risk of issue.risks) {
      const line = el("p", autodev);
      text(line, "Risk issue ");
      link(line, risk.url, `#${risk.number}`);
      text(line, `: ${risk.title}`);
    }
    if (!issue.close_report && !issue.risks.length) {
      el("p", autodev, "No close report and no open risk issue names it.", "wm-quiet");
    }

    const place = section(article, "Roadmap");
    const labels = el("span", null, null, "rm-chips");
    for (const label of issue.labels) el("span", labels, label, "chip");
    const waveLink = issue.wave && issue.wave !== "unplaced"
      ? (() => { const a = el("a", null, issue.wave); a.href = `#wave/${issue.wave}`; return a; })() : "unplaced";
    facts(place, [["Wave", waveLink], ["Theme", issue.theme], ["Lead", issue.lead ? "yes, named in its wave" : ""],
      ["Labels", issue.labels.length ? labels : "none"]]);
    if (!issue.seen) el("p", place, "This issue was not in the data read; it is shown as open and queued.", "wm-quiet");

    const links = el("div", el("section", article, null, "wm-sec"), null, "links");
    link(links, issue.url, "Open on GitHub");
    if (issue.prs[0]) link(links, issue.prs[0].url, `Pull request #${issue.prs[0].number}`);
  }

  // --- 4. the server ------------------------------------------------------------------------------

  function cardBlock(parent, title, wide) {
    const block = el("section", parent, null, "card" + (wide ? " wide" : ""));
    el("h3", block, title);
    return el("div", block, null, "card-body");
  }

  function renderServer(view) {
    const data = app.data;
    const autodev = data.autodev;
    const labels = autodev.labels || {};
    const counts = emptyCounts();
    for (const [stage, count] of Object.entries(data.counts.mapped)) counts[stage] = count;
    renderSummary({ crumbs: [["#map", "Map"], ["#server", "Server"]], title: "Cloud autodev",
      flag: "public comments", ids: `${autodev.trusted_comments} pipeline comments of ${autodev.comments_read} read` +
        (autodev.comments_since ? ` since ${autodev.comments_since.slice(0, 10)}` : "") + ` · data ${stamp(data.generated_at)}`,
      counts, lists: null });

    const scroll = el("div", view, null, "rm-scroll rm-view rm-server");
    el("div", scroll, "The cloud's run list and its private journal are not visible to this page: it reads only " +
      "what the pipeline posts on GitHub: comments and issues that start with the autodev marker and whose author " +
      "belongs to the repository, from the comments of the last 14 days.", "notice");
    const grid = el("div", scroll);
    grid.id = "landing-grid";

    const now = cardBlock(grid, "Now", true);
    const latest = autodev.latest;
    if (!latest) {
      el("p", now, "No trusted pipeline comment in the window read.", "meta");
    } else {
      const line = el("p", now);
      text(line, latest.kind === "state" ? "State comment" : latest.kind === "selection" ? "Selection" : "Pipeline comment");
      if (latest.number) {
        text(line, " on ");
        link(line, latest.url, `#${latest.number}`);
      }
      text(line, `, ${ago(latest.updated_at)}`);
      if (latest.headline) {
        text(line, ": ");
        el("b", line, latest.headline);
      }
      facts(now, [["Branch", latest.branch], ["Head", latest.head ? latest.head.slice(0, 12) : ""], ["Gate", latest.gate],
        ["Kit", latest.kit], ["When", stamp(latest.updated_at)]]);
    }
    const stateEvent = autodev.state;
    const stateBlock = el("div", now, null, "card-body");
    el("h4", stateBlock, "Newest state comment");
    if (!stateEvent) {
      el("p", stateBlock, "None in the window read: the pull request's state appears here once the pipeline writes one.",
        "meta");
    } else {
      const where = el("p", stateBlock);
      text(where, "On ");
      link(where, stateEvent.url, `#${stateEvent.number}`);
      text(where, `, ${ago(stateEvent.updated_at)}`);
      autodevFacts(stateBlock, Object.assign({ when: stateEvent.updated_at, gate: stateEvent.gate, kit: stateEvent.kit },
        stateEvent.state || { unreadable: true }));
    }

    const pipe = cardBlock(grid, "Pipeline");
    const steps = el("ol", pipe, null, "diagram");
    SERVER_STEPS.forEach(([key, words, meaning], index) => {
      if (index) el("li", steps, "↓", "arrow").setAttribute("aria-hidden", "true");
      const item = el("li", steps, null, "step");
      if (autodev.step && autodev.step.step === key) {
        item.classList.add("lit");
        item.setAttribute("aria-current", "step");
      }
      el("strong", item, words);
      el("span", item, meaning);
    });
    el("p", pipe, autodev.step ? `Lit: ${autodev.step.why}.` : "", "meta");

    const picks = cardBlock(grid, "Recent selections");
    if (!autodev.selections.length) el("p", picks, "None in the window read.", "meta");
    for (const pick of autodev.selections) {
      const line = el("p", picks);
      text(line, "On ");
      link(line, pick.url, pick.number ? `#${pick.number}` : "a comment");
      text(line, `, ${stamp(pick.updated_at)}`);
      if (pick.table && pick.table.length) {
        const table = el("table", picks, null, "rm-score");
        pick.table.forEach((row, rowIndex) => {
          const tr = el("tr", table);
          for (const cell of row) el(rowIndex ? "td" : "th", tr, cell);
        });
      }
    }

    const reports = cardBlock(grid, "Close reports");
    if (!autodev.close_reports.length) el("p", reports, "No close report yet.", "meta");
    const reportList = el("ul", reports, null, "rm-list");
    for (const report of autodev.close_reports) {
      const item = el("li", reportList);
      link(item, report.url, `#${report.number}`);
      text(item, " closes ");
      link(item, issueOf(report.issue) ? `#issue/${report.issue}` : null, `#${report.issue}`);
      el("span", item, (report.created_at || "").slice(0, 10), "chip");
      el("small", item, report.title);
    }

    const risks = cardBlock(grid, "Open risk issues");
    if (!autodev.risks.length) el("p", risks, "No open risk issue.", "meta");
    const riskList = el("ul", risks, null, "rm-list");
    for (const risk of autodev.risks) {
      const item = el("li", riskList);
      link(item, risk.url, `#${risk.number}`);
      for (const number of risk.issues) {
        if (issueOf(number)) link(item, `#issue/${number}`, `#${number}`, "chip");
      }
      el("small", item, risk.title);
    }

    const labelCard = cardBlock(grid, "Labels on open issues and pull requests");
    const chips = el("div", labelCard, null, "rm-chips");
    for (const [name, count] of Object.entries(labels)) {
      const chip = el("span", chips, null, "chip");
      text(chip, name + " ");
      el("b", chip, String(count));
    }
  }

  // --- routing ------------------------------------------------------------------------------------

  function parseRoute() {
    let hash = "";
    try { hash = decodeURIComponent(location.hash.slice(1)); } catch (_) { hash = ""; }
    let match = /^wave\/(W\d+|unplaced)$/.exec(hash);
    if (match && (match[1] === "unplaced" ? app.data.unplaced.length : waveOf(match[1]))) {
      return { view: "wave", wave: match[1] };
    }
    match = /^issue\/(\d+)$/.exec(hash);
    if (match && issueOf(match[1])) {
      const issue = issueOf(match[1]);
      return { view: "issue", wave: issue.wave && issue.wave !== "unplaced" ? issue.wave : "unplaced", issue: issue.number };
    }
    if (hash === "server") return { view: "server" };
    return { view: "map" };
  }

  function render(focus) {
    if (!app.data) return;
    const route = parseRoute();
    if (!app.route || app.route.wave !== route.wave) app.filter = null;
    app.route = route;
    if (route.wave) app.lastWave = route.wave;
    for (const tab of document.querySelectorAll("#tabs > a")) {
      const on = tab.dataset.route === (route.view === "issue" ? "wave" : route.view);
      if (on) tab.setAttribute("aria-current", "page"); else tab.removeAttribute("aria-current");
    }
    $("tab-wave").href = `#wave/${app.lastWave}`;
    const chip = $("autodev-chip");
    if (route.view === "server") chip.setAttribute("aria-current", "page"); else chip.removeAttribute("aria-current");
    const view = $("rm-view");
    view.replaceChildren();
    view.className = "rm-view";
    if (route.view === "map") renderMap(view);
    else if (route.view === "server") renderServer(view);
    else renderBoard(view, route.wave, route.issue || null);
    const words = { map: "Map", wave: route.wave, issue: `#${route.issue}`, server: "Server" }[route.view];
    document.title = `${words} · Agents-Core roadmap`;
    $("wm-live").textContent = `${words}: ${$("wm-title").textContent}`;
    if (focus) $("wm-title").focus({ preventScroll: true });
    renderChip();
  }

  function renderChip() {
    const chip = $("sync-chip");
    const data = app.data;
    if (!data) return;
    if (data.mode === "fixture") {
      chip.textContent = "offline fixture";
      chip.dataset.tone = "warn";
      chip.title = "Built from the test fixture, not from GitHub";
      return;
    }
    const age = (Date.now() - Date.parse(data.generated_at)) / 60000;
    chip.textContent = `data ${ago(data.generated_at)}`;
    chip.dataset.tone = age > STALE_MINUTES ? "warn" : "ok";
    const built = builtFrom(data);
    chip.title = `Read from GitHub at ${stamp(data.generated_at)}${built ? `, ${built}` : ""}; the workflow refreshes it every 20 minutes`;
  }

  // --- theme: no attribute follows the system, data-theme="light" or "dark" overrides it ----------

  function storedTheme() { try { return localStorage.getItem(THEME_KEY); } catch (_) { return null; } }

  function setTheme(theme, remember) {
    const root = document.documentElement;
    if (theme !== "light" && theme !== "dark") theme = "auto";
    if (theme === "auto") root.removeAttribute("data-theme"); else root.setAttribute("data-theme", theme);
    for (const button of $("theme").children) {
      const on = button.dataset.theme === theme;
      button.classList.toggle("active", on);
      button.setAttribute("aria-pressed", String(on));
    }
    if (remember) { try { localStorage.setItem(THEME_KEY, theme); } catch (_) { /* private mode */ } }
  }

  // --- loading ------------------------------------------------------------------------------------

  function usable(data) {
    const autodev = data && data.autodev;
    return Boolean(data && data.schema === 1 && Array.isArray(data.waves) && data.issues && typeof data.issues === "object"
      && Array.isArray(data.unplaced) && data.counts && stageCounts(data.counts.mapped) && stageCounts(data.counts.unplaced)
      && data.roadmap
      && autodev && Array.isArray(autodev.selections) && Array.isArray(autodev.close_reports)
      && Array.isArray(autodev.risks) && autodev.labels && typeof autodev.labels === "object");
  }

  // The summary and the bars add these up, so every stage needs a count.
  function stageCounts(counts) {
    return Boolean(counts && typeof counts === "object"
      && Object.keys(STAGES).every((stage) => Number.isInteger(counts[stage]) && counts[stage] >= 0));
  }

  // Refreshes can overlap, and a slow response may finish after a newer one: install only a
  // snapshot newer than the one on display. A snapshot without a readable time never replaces one.
  function newer(data, shown) {
    const next = Date.parse(data.generated_at), current = Date.parse(shown.generated_at);
    if (Number.isNaN(next)) return false;
    return Number.isNaN(current) || next > current;
  }

  async function load() {
    const page = $("workmap-page");
    try {
      const response = await fetch("data.json", { cache: "no-store" });
      if (!response.ok) throw new Error(`data.json answered HTTP ${response.status}`);
      const data = await response.json();
      if (!usable(data)) throw new Error("data.json does not have the shape this page reads (schema 1)");
      if (app.data && !newer(data, app.data)) return;
      const previous = app.data, filter = app.filter;
      app.data = data;
      page.dataset.state = "ready";
      try {
        render(false);
      } catch (error) {
        // Keep the last view that could be drawn; without one the error panel below shows.
        app.data = previous;
        app.filter = filter;
        if (previous) render(false);
        throw error;
      }
    } catch (error) {
      if (app.data) {
        $("sync-chip").dataset.tone = "warn";
        $("sync-chip").title = `The last refresh failed: ${error && error.message ? error.message : error}`;
        return;
      }
      page.dataset.state = "error";
      $("rm-error-text").textContent = error && error.message ? error.message : String(error);
    }
  }

  for (const button of $("theme").children) button.addEventListener("click", () => setTheme(button.dataset.theme, true));
  try {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => setTheme(storedTheme(), false));
  } catch (_) { /* old browsers */ }
  setTheme(storedTheme(), false);
  window.addEventListener("hashchange", () => render(true));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && app.route && app.route.view === "issue") location.hash = `#wave/${app.route.wave}`;
  });
  load();
  setInterval(load, REFRESH_MS);
  setInterval(renderChip, 60 * 1000);
})();
