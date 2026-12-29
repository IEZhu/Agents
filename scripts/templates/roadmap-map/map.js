// The roadmap map: its levels over data.json, drawn with the web UI's own components.
// 1 Map (#map): the summary and the waves on a timeline. 2 Wave (#wave/W3): the wave's issues as
// Work map cards in pipeline columns. 3 Issue (#issue/640): the wave with the issue's panel open.
// 4 Server (#server): what the cloud autodev shows in its public comments. For you (#owner): what
// waits for the owner's decision, merge or reading, and the owner's pull requests. Stack (#stack):
// the cloud's self-development pull requests from dev upward, and the usage gate. Changes (#changes):
// what changed in the last 1, 3 or 7 days. Review rounds (#rounds): each open pull request's bot rounds,
// their findings by severity, and a flag where findings keep landing in one file or folder.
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
    superseded: "replaced", blocked: "slash", needs_attention: "bang", disputed: "neq" };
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
    ["waiting_for_owner", "Waiting for you",
      "the pipeline's review is complete, or it holds the pull request for you, and nothing stops the merge"],
    ["in_dev", "In dev", "merged into dev; open until a promotion to main or the owner closes it"],
    ["done", "Done", "closed"]];
  const SERVER_STEPS = [["gate", "Gate", "the usage gate decides whether a run may start"],
    ["selection", "Selection", "open issues are scored and one is taken"],
    ["implementation", "Implementation", "the selected issue is worked on in a cloud session"],
    ["review", "Review rounds", "bots and reviewers, one round per pushed head"],
    ["state", "State", "the review is complete: the pull request waits for the owner"],
    ["close_report", "Close report", "an issue that records what a run closed"]];

  // The Changes level's windows in days, the last choice kept in this browser.
  const WINDOW_KEY = "agents-core.roadmap.changes-days";
  const WINDOWS = [1, 3, 7];
  // The kinds of change: [kind, one, many, the status whose disc its tile borrows, its chip in the feed,
  // the tone of that chip].
  const CHANGE_KINDS = [["pull_merged", "pull request merged", "pull requests merged", "accepted", "merged", "ok"],
    ["pull_opened", "pull request opened", "pull requests opened", "prepared", "opened", "busy"],
    ["issue_opened", "issue opened", "issues opened", "planned", "new issue", ""],
    ["issue_closed", "issue closed", "issues closed", "verified", "closed", "ok"],
    ["close_report", "close report", "close reports", "validated", "close report", ""],
    ["risk", "risk issue", "risk issues", "disputed", "risk issue", "warn"],
    ["pipeline", "pipeline change", "pipeline changes", "needs_attention", "pipeline", "busy"],
    ["state_report", "unverified state report", "unverified state reports", "planned", "unverified state", ""],
    ["decision", "decision", "decisions", "needs_attention", "decision", "warn"]];
  const REVIEW_WORDS = { blocked: "blocked", waiting_bots: "waiting for the bots", complete: "review complete",
    complete_with_followups: "review complete with follow-ups" };
  // A round's findings by severity, highest first: the bands of both bots' own words.
  const SEVERITIES = ["high", "medium", "low", "unrated"];

  const app = { data: null, route: null, filter: null, lastWave: "W0", days: 7 };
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

  // The issues of the waves and the unplaced ones by stage: a summary's lists name both, so its tiles count both.
  function allCounts(data) {
    return Object.fromEntries(Object.keys(STAGES).map((stage) =>
      [stage, data.counts.mapped[stage] + data.counts.unplaced[stage]]));
  }

  // A list the data may lack, as when a page meets a data.json written before the field existed.
  function asList(value) {
    return Array.isArray(value) ? value : [];
  }

  // What stops the merge of the pull request that rule 4 picked for an issue, in words: such an issue is blocked
  // and not waiting for the owner. Empty for every other issue.
  function mergeReasons(issue) {
    const blocked = ((issue || {}).rule || {}).blocked;
    return asList(blocked && blocked.reasons);
  }

  // The owner's pull requests that are ready to merge: the Map's Waiting for you slot lists them.
  function readyPulls(data) {
    return asList(data.owner_pulls).filter((pull) => pull && pull.ready === true);
  }

  function counted(count, one, many) {
    return `${count} ${count === 1 ? one : many}`;
  }

  // The For you level's count, a chip in the Map's Waiting for you slot that opens the level.
  function forYouLead(data) {
    const owner = data.owner || {};
    const parts = [[asList(owner.decisions).length, "decision", "decisions"],
      [asList(owner.ready).length, "pull request ready to merge", "pull requests ready to merge"],
      [asList(owner.close_reports).length, "close report", "close reports"],
      [asList(owner.risks).length, "new risk issue", "new risk issues"]];
    const count = parts.reduce((all, [number]) => all + number, 0);
    return { href: "#owner", words: `${count} for you`,
      title: `${parts.map(([number, one, many]) => counted(number, one, many)).join(", ")}: open For you` };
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

    // A level that counts groups rather than the map's progress (For you, Stack) shows a tile per group
    // and no progress bar.
    const groups = options.groups || null;
    const counts = options.counts || emptyCounts();
    const total = sum(counts);
    const bar = wmBar($("wm-progress"), barParts(counts), barLabel(counts));
    const progress = $("wm-progress-text");
    progress.replaceChildren();
    for (const element of [bar, progress]) {
      if (groups) element.setAttribute("hidden", ""); else element.removeAttribute("hidden");
    }
    el("b", progress, String(counts.done));
    text(progress, ` of ${total} done`);
    if (counts.in_dev) text(progress, ` · ${counts.in_dev} in dev`);
    const tiles = $("wm-tiles");
    tiles.replaceChildren();
    tiles.setAttribute("aria-label", options.tilesLabel || (groups ? "What waits for you"
      : options.filterable ? "Dim all but one stage" : "Stages"));
    // A level with more groups than one row holds (Changes) lets its tiles wrap.
    if (options.wrap) tiles.dataset.wrap = ""; else delete tiles.dataset.wrap;
    if (app.filter && !CATEGORIES.some(([cat, , , stages]) => cat === app.filter && stages.some((s) => counts[s]))) {
      app.filter = null;
    }
    for (const [category, words, face, count] of groups || []) {
      const tile = el("span", tiles, null, "wm-tile");
      tile.dataset.cat = category;
      tile.dataset.status = face;
      disc(face, tile);
      el("b", tile, String(count));
      text(tile, " " + words);
    }
    for (const [category, words, face, stages] of groups ? [] : CATEGORIES) {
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
    for (const [key, label, numbers, pulls, lead] of options.lists || []) {
      renderSlot(lists, key, label, numbers, pulls || [], lead);
    }
  }

  // A slot of the summary: a label, a lead chip when the slot has one (the For you count), the issues it
  // names, each a chip that opens the issue, then the pull requests it names, each a chip that opens the
  // pull request on GitHub. A chip says what stops a merge; a slot that says so takes a row of its own and
  // names every such issue.
  function renderSlot(parent, key, label, numbers, pulls, lead) {
    const list = el("div", parent, null, "wm-list");
    list.dataset.list = key;
    const head = el("span", list, null, "wm-list-label");
    if (key === "run" && numbers.length) el("span", head, null, "wm-pulse").setAttribute("aria-hidden", "true");
    text(head, label);
    if (lead) {
      const chip = link(list, lead.href, null, "wm-jump");
      chip.dataset.status = "needs_attention";
      chip.title = lead.title;
      disc("needs_attention", chip);
      el("span", chip, lead.words);
    }
    if (!numbers.length && !pulls.length) {
      if (!lead) el("span", list, "none", "wm-list-none");
      return;
    }
    const stopped = numbers.filter((number) => mergeReasons(issueOf(number)).length).length;
    const shown = Math.max(4, stopped);
    if (stopped) list.dataset.span = "";
    for (const number of numbers.slice(0, shown)) {
      const issue = issueOf(number);
      if (!issue) continue;
      const chip = link(list, `#issue/${issue.number}`, null, "wm-jump");
      const reasons = mergeReasons(issue).join("; ");
      chip.dataset.status = STAGES[issue.stage].status;
      chip.title = `#${issue.number} — ${issue.title} (${STAGE_WORDS[issue.stage]})`;
      if (reasons) chip.title += `: ${reasons}`;
      disc(STAGES[issue.stage].status, chip);
      el("span", chip, `#${issue.number}${reasons ? ` ${reasons}` : ""}`);
    }
    if (numbers.length > shown) el("span", list, `and ${numbers.length - shown} more`, "wm-list-more");
    const status = STAGES.waiting_for_owner.status;
    for (const pull of pulls) {
      const chip = link(list, pull.url, null, "wm-jump");
      chip.dataset.status = status;
      chip.title = `Pull request #${pull.number} — ${pull.title} (${pull.why})`;
      disc(status, chip);
      el("span", chip, `PR #${pull.number}`);
    }
  }

  // pulls: the owner's pull requests that no mapped issue names and that are ready to merge
  // (readyPulls); Waiting for you shows them after its issues, and lead, the For you count, before them.
  // Blocked begins with the issues that would wait for the owner if nothing stopped the merge.
  function slots(numbers, pulls, lead) {
    const by = (stages) => numbers.filter((number) => stages.includes((issueOf(number) || {}).stage));
    const stops = (number) => mergeReasons(issueOf(number)).length > 0;
    const blocked = by(["blocked"]);
    return [["you", "Waiting for you", by(["waiting_for_owner"]), Array.isArray(pulls) ? pulls : [], lead || null],
      ["run", "In work", by(["in_progress", "in_review"])], ["next", "Next", by(["next", "ready"])],
      ["attn", "Blocked", blocked.filter(stops).concat(blocked.filter((number) => !stops(number)))]];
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
    const ids = [`snapshot ${roadmap.snapshot}`];
    if (roadmap.open_at_snapshot) ids.push(`${roadmap.open_at_snapshot} open then`);
    if (roadmap.rate_per_week) ids.push(`planned ${roadmap.rate_per_week} issues a week`);
    if (data.promotion) ids.push(`last release #${data.promotion.number} on ${(data.promotion.merged_at || "").slice(0, 10)}`);
    ids.push(`data ${stamp(data.generated_at)}`);
    const allNumbers = Object.keys(data.issues).map(Number);
    renderSummary({ title: roadmap.title, flag: data.mode === "fixture" ? "fixture" : "live",
      flagClosed: data.mode !== "fixture", ids: ids.join(" · "), counts: allCounts(data),
      lists: slots(allNumbers.concat(data.unplaced.map((item) => item.number)), readyPulls(data), forYouLead(data)) });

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
    const reasons = mergeReasons(issue);
    if (reasons.length) node.title += `: ${reasons.join("; ")}`;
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
    for (const reason of reasons) el("span", meta, reason, "rm-stop");
    if (issue.risks.length) {
      const risk = el("span", meta, null, "wm-risk");
      risk.dataset.risk = "critical";
      icon("risk2", risk);
    }
    const spoken = [`issue ${issue.number}`, issue.title, STAGE_WORDS[issue.stage]];
    if (issue.lead) spoken.push("lead issue of its wave");
    if (pull) spoken.push(`pull request ${pull.number}${pull.released ? ", released" : ""}`);
    if (reasons.length) spoken.push(`not ready to merge: ${reasons.join(", ")}`);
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
    const reasons = mergeReasons(issue);
    for (const reason of reasons) el("span", state, reason, "rm-stop");
    for (const risk of issue.risks) {
      const tag = link(state, risk.url, null, "wm-risk-tag");
      tag.dataset.risk = "critical";
      icon("risk2", tag);
      text(tag, `risk #${risk.number}`);
      tag.title = risk.title;
    }

    const rule = section(article, "Stage");
    const decided = el("p", rule, `Rule ${issue.rule.n} of 10: ${issue.rule.text}.`);
    if (issue.rule.url) {
      text(decided, " ");
      link(decided, issue.rule.url, "Read the comment");
    }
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
      el("p", pipeline, reasons.length ? `Stopped before it can wait for you: ${reasons.join("; ")}.`
        : issue.stage === "blocked" ? "Off the pipeline: labelled autodev:blocked."
          : "Off the pipeline: closed as not planned.", "wm-quiet");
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
      const stopped = pull.merge && pull.merge.state !== "clean";
      if (pull.owner_review && (pull.hold || !stopped)) {
        el("span", item, pull.hold ? "blocked for you" : "waiting for you", "chip warn");
      }
      if (pull.state === "open") mergeChips(item, pull.merge);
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
    renderSummary({ crumbs: [["#map", "Map"], ["#server", "Server"]], title: "Cloud autodev",
      flag: "public comments", ids: `${autodev.trusted_comments} pipeline comments of ${autodev.comments_read} read` +
        (autodev.comments_since ? ` since ${autodev.comments_since.slice(0, 10)}` : "") + ` · data ${stamp(data.generated_at)}`,
      counts: allCounts(data), lists: null });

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

  // --- pull requests in words: their checks, bots and threads -------------------------------------

  // A head's check runs in words, and a tone that the chip's colour only repeats.
  function ciWords(ci) {
    if (!ci || !ci.read) return ["checks not read", ""];
    if (!ci.total) return ["no check ran", "warn"];
    const parts = [`${ci.success + ci.skipped} of ${ci.total} passed or skipped`];
    if (ci.failed) parts.push(`${ci.failed} failed`);
    if (ci.cancelled) parts.push(`${ci.cancelled} cancelled`);
    if (ci.running + ci.queued) parts.push(`${ci.running + ci.queued} running or queued`);
    if (ci.other) parts.push(`${ci.other} neutral or other`);
    if (!ci.complete) parts.push("more than the page read");
    const tone = { green: "ok", failing: "danger", pending: "busy", cancelled: "warn", other: "warn" }[ci.state] || "";
    return [`CI ${parts.join(", ")}`, tone];
  }

  function botWords(bots) {
    const word = (name, done) => `${name} ${done === true ? "on this head" : done === false ? "not on this head" : "not read"}`;
    return [word("CodeRabbit", (bots || {}).coderabbit), word("Copilot", (bots || {}).copilot)];
  }

  function chip(parent, words, tone) {
    const element = el("span", parent, words, "chip");
    if (tone) element.dataset.tone = tone;
    return element;
  }

  // What stops a pull request's merge, a chip per reason; one chip when GitHub says that nothing does.
  function mergeChips(parent, merge) {
    if (!merge) return;
    if (merge.state === "clean") chip(parent, "no conflict, open thread or failed check", "ok");
    for (const reason of asList(merge.reasons)) chip(parent, reason, "warn");
  }

  // A pull request's state as chips: its base, a draft, its checks, its bots and what stops its merge.
  function pullChips(parent, pull) {
    const chips = el("span", parent, null, "rm-chips");
    chip(chips, pull.stacked_on ? `on #${pull.stacked_on}, ${pull.base}` : `into ${pull.base}`);
    if (pull.draft) chip(chips, "draft");
    if (pull.checked) {
      chip(chips, ...ciWords(pull.ci));
      const [rabbit, copilot] = botWords(pull.bots);
      chip(chips, rabbit, pull.bots && pull.bots.coderabbit ? "ok" : "");
      chip(chips, copilot, pull.bots && pull.bots.copilot ? "ok" : "");
    } else {
      chip(chips, "reviews not read");
    }
    mergeChips(chips, pull.merge);
    return chips;
  }

  function percent(value) {
    return typeof value === "number" && Number.isFinite(value) ? `${Math.round(value * 100)}%` : "";
  }

  // --- 5. for you ---------------------------------------------------------------------------------

  // The Decisions card's note on the bot-round limit, with the default the map assumes as data.json gives it.
  function roundLimitNote(owner) {
    const limit = Number.isInteger((owner || {}).bot_round_limit) ? owner.bot_round_limit : 3;
    return `${limit} is the default bot-round limit the map assumes, since it cannot read the runner's ` +
      "configuration: a limit the pipeline's own state comment names is used instead, and each reason says " +
      "which applies.";
  }

  function renderOwner(view) {
    const data = app.data;
    const owner = data.owner || {};
    const decisions = asList(owner.decisions), ready = asList(owner.ready), reports = asList(owner.close_reports);
    const risks = asList(owner.risks), pulls = asList(data.owner_pulls);
    const days = Number.isInteger(owner.risk_days) ? owner.risk_days : 7;
    const lead = forYouLead(data);
    const one = (count, single, many) => count === 1 ? single : many;
    renderSummary({ crumbs: [["#map", "Map"], ["#owner", "For you"]], title: "For you", flag: lead.words,
      ids: `what waits for your decision, your merge or your reading · data ${stamp(data.generated_at)}`, lists: null,
      groups: [["you", one(decisions.length, "decision", "decisions"), "needs_attention", decisions.length],
        ["dev", "ready to merge", "accepted", ready.length],
        ["review", one(reports.length, "close report", "close reports"), "validated", reports.length],
        ["risk", one(risks.length, "new risk", "new risks"), "disputed", risks.length],
        ["mine", one(pulls.length, "pull request of yours", "pull requests of yours"), "planned", pulls.length]] });

    const scroll = el("div", view, null, "rm-scroll rm-view rm-cards");
    const grid = el("div", scroll);
    grid.id = "landing-grid";

    const decide = cardBlock(grid, "Decisions", true);
    if (!decisions.length) el("p", decide, "Nothing waits for your decision.", "meta");
    const decideList = el("ul", decide, null, "rm-list");
    for (const item of decisions) {
      const row = el("li", decideList);
      link(row, item.url, `${item.kind === "pull" ? "PR " : ""}#${item.number}`);
      chip(row, item.kind === "pull" ? "blocked for you" : "on hold for you", "warn");
      for (const reason of asList(item.merge)) chip(row, reason, "warn");
      if (item.kind === "issue" && issueOf(item.number)) link(row, `#issue/${item.number}`, "on the map", "chip");
      for (const number of asList(item.issues)) if (issueOf(number)) link(row, `#issue/${number}`, `#${number}`, "chip");
      el("small", row, item.title);
      const why = el("small", row, `Why: ${item.why}. `, "rm-why");
      if (item.comment) link(why, item.comment, "Read the comment");
    }
    el("p", decide, roundLimitNote(owner), "meta");

    const merge = cardBlock(grid, "Ready to merge");
    if (!ready.length) el("p", merge, "No pull request is ready to merge.", "meta");
    const mergeList = el("ul", merge, null, "rm-list");
    for (const pull of ready) {
      const row = el("li", mergeList);
      link(row, pull.url, `PR #${pull.number}`);
      chip(row, ...ciWords(pull.ci));
      el("small", row, pull.title);
      el("small", row, `${pull.why}.`, "rm-why");
    }
    el("p", merge, "Ready means every check run concluded success or skipped, CodeRabbit and Copilot reviewed the " +
      "current head, every review thread is resolved, and GitHub finds no conflict with dev. GitHub works that " +
      "out only once it is asked: until it has, a pull request reads as merge state not known yet, never as ready.",
    "meta");

    const wait = cardBlock(grid, "Close reports waiting");
    if (!reports.length) el("p", wait, "No close report waits.", "meta");
    const waitList = el("ul", wait, null, "rm-list");
    for (const report of reports) {
      const row = el("li", waitList);
      link(row, report.url, `#${report.number}`);
      text(row, " closes ");
      link(row, issueOf(report.issue) ? `#issue/${report.issue}` : null, `#${report.issue}`);
      chip(row, (report.created_at || "").slice(0, 10));
      el("small", row, report.title);
    }
    el("p", wait, "A close report lists what its run proposes and waits for you until you close it.", "meta");

    const fresh = cardBlock(grid, `Risks of the last ${days} days`);
    if (!risks.length) el("p", fresh, "No risk issue opened in that time.", "meta");
    const riskList = el("ul", fresh, null, "rm-list");
    for (const risk of risks) {
      const row = el("li", riskList);
      link(row, risk.url, `#${risk.number}`);
      chip(row, (risk.created_at || "").slice(0, 10));
      for (const number of asList(risk.issues)) if (issueOf(number)) link(row, `#issue/${number}`, `#${number}`, "chip");
      el("small", row, risk.title);
    }

    const mine = cardBlock(grid, "Your pull requests", true);
    if (!pulls.length) el("p", mine, "No open pull request of yours that no mapped issue names.", "meta");
    const mineList = el("ul", mine, null, "rm-list");
    for (const pull of pulls) {
      const row = el("li", mineList);
      link(row, pull.url, `PR #${pull.number}`);
      if (pull.ready) chip(row, "ready to merge", "ok");
      pullChips(row, pull);
      for (const number of asList(pull.issues)) if (issueOf(number)) link(row, `#issue/${number}`, `#${number}`, "chip");
      el("small", row, pull.title);
      if (!pull.ready) el("small", row, `Not ready: ${pull.why}.`, "rm-why");
    }
    el("p", mine, "A member's open pull request toward dev that is not a self-development one and that no issue in " +
      "a wave names. The map reads no account name, so it cannot tell your account from another member's.", "meta");
  }

  // --- 6. the stack and the usage gate -----------------------------------------------------------

  // The stack top first, as it is drawn above dev: each pull request with whether the next one down is
  // the one it is stacked on, so an arrow joins them.
  function stackSteps(stack) {
    const top = asList(stack).slice().reverse();
    return top.map((pull, index) => ({ pull, arrow: index + 1 < top.length && pull.stacked_on === top[index + 1].number }));
  }

  function gateFacts(gate) {
    return [["Seven-day use", percent(gate.seven_day)], ["Cap", percent(gate.limit)], ["Line", percent(gate.line)],
      ["Resets", gate.reset ? stamp(gate.reset) : ""], ["Five-hour use", percent(gate.five_hour)], ["Stage", gate.stage],
      ["Reported", gate.reported]];
  }

  // The seven-day use as a bar: the line dashed, the cap in the danger colour; drawn with attributes only.
  function meter(parent, gate) {
    if (typeof gate.seven_day !== "number") return null;
    const clamp = (value) => Math.max(0, Math.min(1, value));
    const level = typeof gate.limit === "number" && gate.seven_day >= gate.limit ? "over"
      : typeof gate.line === "number" && gate.seven_day >= gate.line ? "near" : "under";
    const svg = svgEl("svg", parent, { class: "rm-meter", viewBox: "0 0 100 8", preserveAspectRatio: "none", role: "img",
      "aria-label": `Seven-day use ${percent(gate.seven_day)}` + (typeof gate.limit === "number" ? ` of a ${percent(gate.limit)} cap` : "") });
    svgEl("rect", svg, { class: "rm-meter-track", x: 0, y: 0, width: 100, height: 8 });
    svgEl("rect", svg, { class: "rm-meter-used", "data-level": level, x: 0, y: 0,
      width: (clamp(gate.seven_day) * 100).toFixed(2), height: 8 });
    for (const [value, className] of [[gate.line, "rm-meter-line"], [gate.limit, "rm-meter-cap"]]) {
      if (typeof value !== "number") continue;
      const x = (clamp(value) * 100).toFixed(2);
      svgEl("line", svg, { class: className, x1: x, x2: x, y1: 0, y2: 8 });
    }
    return svg;
  }

  function renderStack(view) {
    const data = app.data;
    const stack = asList(data.stack);
    const gate = (data.autodev || {}).gate || null;
    const counts = emptyCounts();
    for (const pull of stack) if (counts[pull.stage] !== undefined) counts[pull.stage] += 1;
    // A tile per stage the stack holds, then one per kind of notice: the stack never reaches done, so the
    // summary counts stages, not progress.
    const groups = CATEGORIES.map(([category, words, face, stages]) =>
      [category, words, face, stages.reduce((all, stage) => all + counts[stage], 0)]).filter((group) => group[3]);
    for (const [kind, single, many] of [["held", "held update", "held updates"], ["conflict", "conflict", "conflicts"]]) {
      const count = stack.filter((pull) => pull.notice && pull.notice.kind === kind).length;
      if (count) groups.push(["you", count === 1 ? single : many, "needs_attention", count]);
    }
    const ids = [`self-development pull requests from dev upward · data ${stamp(data.generated_at)}`];
    if (gate && typeof gate.seven_day === "number") {
      ids.unshift(`gate ${percent(gate.seven_day)}` + (typeof gate.limit === "number" ? ` of ${percent(gate.limit)}` : ""));
    }
    renderSummary({ crumbs: [["#map", "Map"], ["#stack", "Stack"]], title: "Autodev stack",
      flag: counted(stack.length, "pull request", "pull requests"), ids: ids.join(" · "), groups, lists: null });

    const scroll = el("div", view, null, "rm-scroll rm-view rm-cards");
    const grid = el("div", scroll);
    grid.id = "landing-grid";

    const chain = cardBlock(grid, "From dev upward", true);
    if (!stack.length) el("p", chain, "No open self-development pull request.", "meta");
    const steps = el("ol", chain, null, "rm-stack");
    for (const { pull, arrow } of stackSteps(stack)) {
      const stage = STAGES[pull.stage] || STAGES.in_review;
      const item = el("li", steps, null, "rm-stack-pr");
      if (stage.you) item.dataset.who = "you";
      const head = el("div", item, null, "rm-stack-head");
      const word = el("span", head, null, "wm-chip");
      word.dataset.status = stage.status;
      disc(stage.status, word);
      text(word, STAGE_WORDS[pull.stage] || pull.stage);
      if (stage.you) el("span", head, "you", "wm-you");
      link(head, pull.url, `PR #${pull.number}`);
      el("span", head, pull.title, "rm-stack-title");
      const chips = pullChips(item, pull);
      if (pull.autodev) {
        const state = pull.autodev.unreadable ? "autodev state unreadable"
          : `autodev ${pull.autodev.review_status || "state"}${Number.isInteger(pull.autodev.rounds) ? `, round ${pull.autodev.rounds}` : ""}`;
        link(chips, pull.autodev.url, state, "chip");
      }
      for (const number of asList(pull.issues)) if (issueOf(number)) link(chips, `#issue/${number}`, `#${number}`, "chip");
      const why = el("p", item, `${pull.rule}.`, "wm-quiet");
      if (pull.comment && pull.hold) {
        text(why, " ");
        link(why, pull.comment, "Read the comment");
      }
      if (pull.notice) {
        const notice = el("div", item, pull.notice.kind === "held"
          ? "The newest pipeline comment on it says a stack update was held: the branch below did not merge into this one. "
          : "The newest pipeline comment on it says it conflicts with its base. ", "notice");
        link(notice, pull.notice.url, "Read the comment");
      }
      // The lowest pull request of the first chain closes the list; it merges into dev unless it is stacked
      // on a pull request that is not a self-development one.
      if (arrow || (pull === stack[0] && !pull.stacked_on)) el("li", steps, "↓", "arrow").setAttribute("aria-hidden", "true");
    }
    if (stack.length) el("li", steps, "dev", "rm-stack-dev");
    el("p", chain, "Each pull request merges into the one below it, and the lowest into dev; a stacked one never " +
      "waits for your merge, only for the one below it, but a decision the pipeline leaves to you holds it too.", "meta");

    const block = cardBlock(grid, "Usage gate", true);
    if (!gate) {
      el("p", block, "No trusted pipeline comment read has a GATE line.", "meta");
      return;
    }
    meter(block, gate);
    facts(block, gateFacts(gate));
    const source = el("p", block, null, "meta rm-gate-line");
    text(source, "The newest GATE line, on ");
    link(source, gate.url, gate.number ? `#${gate.number}` : "a comment");
    text(source, `, ${stamp(gate.when)}: `);
    el("code", source, gate.text);
    if (gate.unknown) el("p", block, "The pipeline could not read its usage in the usual shape, so the cap is not known.", "meta");
  }

  // --- 7. changes ---------------------------------------------------------------------------------

  // The window chosen last in this browser. Storage may be blocked, full or absent: then the page shows
  // seven days and keeps a choice for this visit only.
  function storedWindow() {
    try {
      const days = Number(localStorage.getItem(WINDOW_KEY));
      return WINDOWS.includes(days) ? days : WINDOWS[WINDOWS.length - 1];
    } catch (_) {
      return WINDOWS[WINDOWS.length - 1];
    }
  }

  function storeWindow(days) {
    try { localStorage.setItem(WINDOW_KEY, String(days)); } catch (_) { /* blocked or full: kept for this visit */ }
  }

  // The feed's events in the `days` days before the data was read, newest first as the feed holds them.
  function changesIn(changes, days) {
    const until = Date.parse((changes && changes.until) || "");
    const end = Number.isNaN(until) ? Date.now() : until;
    const start = end - days * 24 * 60 * 60 * 1000;
    return asList(changes && changes.events).filter((event) => {
      const at = Date.parse((event && event.at) || "");
      return !Number.isNaN(at) && at >= start && at <= end;
    });
  }

  function kindCounts(events) {
    const counts = Object.fromEntries(CHANGE_KINDS.map(([kind]) => [kind, 0]));
    for (const event of events) if (event && counts[event.kind] !== undefined) counts[event.kind] += 1;
    return counts;
  }

  // An event in words: [the chip of its kind, the chip's tone, what the chip and the link leave unsaid].
  function changeWords(event) {
    const [, , , , word, tone] = CHANGE_KINDS.find(([kind]) => kind === event.kind)
      || [event.kind, "", "", "", String(event.kind), ""];
    const into = event.base ? `into ${event.base}` : "";
    const review = (status) => REVIEW_WORDS[status] || String(status || "");
    if (event.kind === "pull_merged") return [word, tone, into];
    if (event.kind === "pull_opened") return [word, tone, into + (event.draft ? ", a draft" : "")];
    if (event.kind === "issue_closed") {
      return [word, tone, event.reason ? `as ${String(event.reason).replace(/_/g, " ")}` : ""];
    }
    if (event.kind === "close_report") return [word, tone, Number.isInteger(event.issue) ? `of #${event.issue}` : ""];
    if (event.kind === "risk") {
      const named = asList(event.issues).map((number) => `#${number}`);
      return [word, tone, named.length ? `names ${named.join(", ")}` : ""];
    }
    if (event.kind === "pipeline" || event.kind === "state_report") {
      // Only the pipeline's own change takes its status's tone; a report the map cannot tie to it stays quiet.
      const status = event.kind === "pipeline"
        ? { blocked: "warn", complete: "ok", complete_with_followups: "ok" }[event.status] || tone : tone;
      return [word, status, review(event.status) + (event.from ? ` (was ${review(event.from)})` : "")
        + (Number.isInteger(event.rounds) ? `, round ${event.rounds}` : "")];
    }
    if (event.kind === "decision") return [word, tone, event.text || ""];
    return [word, tone, ""];
  }

  function dayWords(date) {
    const moment = Date.parse(`${date}T00:00:00Z`);
    if (Number.isNaN(moment)) return date;
    return `${["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][new Date(moment).getUTCDay()]}, ${shortDate(date)}`;
  }

  function renderChanges(view) {
    const data = app.data;
    const changes = data.changes && typeof data.changes === "object" ? data.changes : null;
    const days = WINDOWS.includes(app.days) ? app.days : WINDOWS[WINDOWS.length - 1];
    const events = changesIn(changes, days);
    const counts = kindCounts(events);
    const span = days === 1 ? "the last day" : `the last ${days} days`;
    renderSummary({ crumbs: [["#map", "Map"], ["#changes", "Changes"]], title: "Changes", flag: span,
      ids: `${counted(events.length, "change", "changes")} in ${span} before the data was read · data ${stamp(data.generated_at)}`,
      lists: null, wrap: true, tilesLabel: "Changes by kind",
      groups: CHANGE_KINDS.map(([kind, one, many, face]) => [kind === "decision" ? "you" : kind,
        counts[kind] === 1 ? one : many, face, counts[kind]]) });

    const scroll = el("div", view, null, "rm-scroll rm-view rm-cards");
    const grid = el("div", scroll);
    grid.id = "landing-grid";
    const card = cardBlock(grid, "What changed", true);
    const bar = el("div", card, null, "rm-window");
    const seg = el("div", bar, null, "seg");
    seg.setAttribute("role", "group");
    seg.setAttribute("aria-label", "Window");
    for (const option of WINDOWS) {
      const button = el("button", seg, option === 1 ? "1 day" : `${option} days`);
      button.type = "button";
      button.classList.toggle("active", option === days);
      button.setAttribute("aria-pressed", String(option === days));
      button.addEventListener("click", () => {
        app.days = option;
        storeWindow(option);
        render(false);
        // The level is drawn anew: the keyboard's focus moves to the button now pressed.
        const pressed = document.querySelector('.rm-window [aria-pressed="true"]');
        if (pressed) pressed.focus();
      });
    }
    el("span", bar, "The choice is kept in this browser.", "wm-quiet");
    if (!changes) {
      el("p", card, "This data.json has no changes feed: the build that wrote it predates the level.", "meta");
      return;
    }
    const cautions = [];
    if (changes.cut) cautions.push(`The feed holds the newest ${asList(changes.events).length} changes only.`);
    const truncated = asList((data.source || {}).truncated);
    if (truncated.length) cautions.push(`These reads stopped at their page bound, so changes may be missing: ${truncated.join(", ")}.`);
    if (cautions.length) el("div", card, cautions.join(" "), "notice");
    if (!events.length) el("p", card, `Nothing changed in ${span} before the data was read.`, "meta");
    const list = el("ol", card, null, "rm-feed");
    let day = "";
    for (const event of events) {
      const date = String(event.at || "").slice(0, 10);
      if (date !== day) {
        day = date;
        el("li", list, dayWords(date), "rm-day");
      }
      const [word, tone, what] = changeWords(event);
      const row = el("li", list, null, "rm-change");
      row.dataset.kind = event.kind;
      const when = el("time", row, stamp(event.at).slice(11, 16), "rm-when");
      when.setAttribute("datetime", String(event.at || ""));
      chip(row, word, tone);
      link(row, event.url, `${event.pull ? "PR " : ""}#${event.number}`);
      if (!event.pull && issueOf(event.number)) link(row, `#issue/${event.number}`, "on the map", "chip");
      if (what) el("span", row, what, "rm-what");
      if (event.kind === "close_report" && issueOf(event.issue)) link(row, `#issue/${event.issue}`, "on the map", "chip");
      if (event.title) el("small", row, event.title);
    }
    el("p", card, "Times are UTC. A pipeline change is a state comment that a self-development pull request's own " +
      "pipeline wrote, whose review status differs from the one before it; any other marked state comment, which " +
      "the map cannot tie to the pipeline, is an unverified state report. A decision is a member's comment that " +
      "opens with the owner's decision, a verdict such as Approved or the owner approved, Decision: or the " +
      "like.", "meta");
  }

  // --- 8. review rounds ---------------------------------------------------------------------------

  function roundWords(round, withFiles) {
    const findings = round.findings || {};
    const parts = SEVERITIES.filter((severity) => findings[severity]).map((severity) => `${findings[severity]} ${severity}`);
    const files = withFiles ? Object.keys(round.files || {}) : [];
    return `Round ${round.n}: ${parts.length ? parts.join(", ") : "no finding"}` + (files.length ? ` in ${files.join(", ")}` : "");
  }

  // The round count the autodev limit of a self-development pull request is judged by, or null where it is
  // not judged: the rounds its pipeline's own state names, which the gate compares with the limit, and only
  // on a row whose reviews and review comments one page held, since beyond a page the rounds read may lack
  // the newest. The rounds read, the heads the bots reviewed, are not the gate's count and judge nothing.
  function limitRounds(row) {
    return Number.isInteger(row.limit) && row.limit > 0 && row.complete === true
      && Number.isInteger(row.pipeline_rounds) && row.pipeline_rounds >= 0 ? row.pipeline_rounds : null;
  }

  // The rounds in words, with the autodev round limit of a self-development pull request where it is judged,
  // and a tone. The pipeline's own count is named where it differs from the rounds read or they may be cut.
  function roundsWords(row) {
    if (!Number.isInteger(row.count)) return ["reviews not read", ""];
    const read = `${row.complete ? "" : "at least "}${counted(row.count, "round", "rounds")}`;
    const named = Number.isInteger(row.pipeline_rounds);
    const words = named && (row.pipeline_rounds !== row.count || !row.complete)
      ? `${read} read; the pipeline counts ${row.pipeline_rounds}` : read;
    const judged = limitRounds(row);
    if (judged === null) return [Number.isInteger(row.limit) ? `${words}, rounds left unknown` : words, ""];
    if (judged > row.limit) return [`${words}, past the autodev limit of ${row.limit}`, "danger"];
    if (judged === row.limit) return [`${words}, the autodev limit`, "warn"];
    return [`${words} of the autodev limit of ${row.limit}`, ""];
  }

  // A pull request's rounds as a strip: a column per round, its findings stacked by severity with the
  // highest at the foot, as tall as its share of the pull request's busiest round; a round without a
  // finding is a short tick. Where the autodev limit is judged (limitRounds), the strip also gets an empty
  // slot for each round left before it and a dashed line after the limit's round, counted back from the
  // newest round read, which stands for the pipeline's latest. Drawn with attributes only.
  function roundStrip(parent, row) {
    const rounds = asList(row.rounds);
    const judged = limitRounds(row);
    const left = judged === null ? 0 : Math.max(0, row.limit - judged);
    const slots = rounds.length + left;
    if (!slots) return null;
    const cell = 16, bar = 12, height = 32, inset = (cell - bar) / 2;
    const width = slots * cell + 2;
    const most = Math.max(1, ...rounds.map((round) => Number(round.total) || 0));
    const svg = svgEl("svg", parent, { class: "rm-strip", viewBox: `0 0 ${width} ${height}`, width, height, role: "img",
      "aria-label": rounds.map((round) => roundWords(round, false)).join("; ") || "No round yet" });
    rounds.forEach((round, index) => {
      const x = index * cell + inset;
      const column = svgEl("g", svg, { "data-round": round.n });
      svgEl("title", column).textContent = roundWords(round, true);
      const total = Number(round.total) || 0;
      if (!total) {
        svgEl("rect", column, { class: "rm-strip-clean", x, y: height - 3, width: bar, height: 3 });
        return;
      }
      const tall = (height - 1) * total / most;
      let y = height;
      for (const severity of SEVERITIES) {
        const count = Number((round.findings || {})[severity]) || 0;
        if (!count) continue;
        const part = Math.max(1.5, tall * count / total);
        y = Math.max(0, y - part);
        svgEl("rect", column, { class: `rm-sev-${severity}`, x, y: y.toFixed(2), width: bar, height: part.toFixed(2) });
      }
    });
    for (let index = rounds.length; index < slots; index += 1) {
      svgEl("rect", svg, { class: "rm-strip-slot", x: index * cell + inset + 0.5, y: 0.5, width: bar - 1, height: height - 1 });
    }
    if (judged !== null) {
      const at = Math.max(0, rounds.length + row.limit - judged) * cell;
      svgEl("line", svg, { class: "rm-strip-limit", x1: at, x2: at, y1: 0, y2: height });
    }
    return svg;
  }

  function renderRounds(view) {
    const data = app.data;
    const rows = asList(data.rounds).filter((row) => row && typeof row === "object");
    const read = rows.filter((row) => row.read).length;
    const flagged = rows.filter((row) => row.repeat).length;
    const limited = rows.filter((row) => limitRounds(row) !== null && limitRounds(row) >= row.limit).length;
    renderSummary({ crumbs: [["#map", "Map"], ["#rounds", "Review rounds"]], title: "Review rounds",
      flag: counted(rows.length, "pull request", "pull requests"),
      ids: `each head that CodeRabbit or Copilot reviewed is one round · data ${stamp(data.generated_at)}`, lists: null,
      tilesLabel: "Review rounds at a glance",
      groups: [["you", flagged === 1 ? "repeats in one place" : "repeat in one place", "needs_attention", flagged],
        ["blocked", "at the round limit", "blocked", limited], ["review", "read", "validated", read],
        ["waiting", "not read", "planned", rows.length - read]] });

    const scroll = el("div", view, null, "rm-scroll rm-view rm-cards");
    const grid = el("div", scroll);
    grid.id = "landing-grid";
    const card = cardBlock(grid, "Open pull requests toward dev", true);
    const keys = el("div", card, null, "rm-keys");
    keys.setAttribute("role", "group");
    keys.setAttribute("aria-label", "Key");
    for (const [key, words] of [["high", "high"], ["medium", "medium"], ["low", "low"], ["unrated", "unrated"],
      ["clean", "no finding"], ["slot", "round left"], ["limit", "autodev round limit"]]) {
      el("span", keys, words, "rm-key").dataset.key = key;
    }
    if (!Array.isArray(data.rounds)) {
      el("p", card, "This data.json has no review rounds: the build that wrote it predates the level.", "meta");
      return;
    }
    if (!rows.length) el("p", card, "No open pull request toward dev.", "meta");
    const list = el("ul", card, null, "rm-rounds");
    for (const row of rows) {
      const item = el("li", list, null, "rm-round-pr");
      if (row.repeat) item.dataset.who = "you";
      const head = el("div", item, null, "rm-stack-head");
      link(head, row.url, `PR #${row.number}`);
      el("span", head, row.title, "rm-stack-title");
      const chips = el("div", item, null, "rm-chips");
      chip(chips, row.stacked_on ? `on #${row.stacked_on}, ${row.base}` : `into ${row.base}`);
      if (row.draft) chip(chips, "draft");
      if (row.self_development) chip(chips, "self-development");
      chip(chips, ...roundsWords(row));
      if (row.autodev) {
        link(chips, row.autodev.url, row.autodev.unreadable ? "autodev state unreadable" : `autodev ${row.autodev.review_status
          || "state"}${Number.isInteger(row.autodev.rounds) ? `, its round ${row.autodev.rounds}` : ""}`, "chip");
      }
      if (!row.read) {
        el("p", item, `Not read: ${row.why}.`, "wm-quiet");
        continue;
      }
      roundStrip(item, row);
      el("p", item, asList(row.rounds).length ? asList(row.rounds).map((round) => roundWords(round, false)).join(" · ")
        : "No bot has reviewed a head of it yet.", "wm-quiet");
      if (row.repeat) {
        el("div", item, `Findings in the ${row.repeat.kind === "file" ? "file" : "folder"} ${row.repeat.path} in ` +
          `${row.repeat.rounds} rounds in a row, ${row.repeat.first} to ${row.repeat.last}: when fixes to one component ` +
          "keep producing findings, its design is the likely cause.", "notice");
      }
      if (!row.complete) el("p", item, "More reviews or review comments than one page holds: later rounds may be missing.", "wm-quiet");
    }
    el("p", card, "A round is a head that CodeRabbit or Copilot reviewed with a body or a finding. Its findings are " +
      "the threads a bot started on that head and the ones CodeRabbit states only in its review body, by each bot's " +
      "own severity: high is CodeRabbit's Critical or Major and Copilot's high. The map reads the reviews of the " +
      "pull requests whose checks it reads, and never those of a draft. The autodev round limit is judged by the " +
      "rounds the pipeline's own state names, which its gate counts and which can differ from the rounds read, and " +
      "only where one page held every review and review comment; elsewhere the rounds left are unknown.", "meta");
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
    if (["server", "owner", "stack", "changes", "rounds"].includes(hash)) return { view: hash };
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
    else if (route.view === "owner") renderOwner(view);
    else if (route.view === "stack") renderStack(view);
    else if (route.view === "changes") renderChanges(view);
    else if (route.view === "rounds") renderRounds(view);
    else renderBoard(view, route.wave, route.issue || null);
    const words = { map: "Map", wave: route.wave, issue: `#${route.issue}`, server: "Server", owner: "For you",
      stack: "Stack", changes: "Changes", rounds: "Review rounds" }[route.view];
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
    chip.title = `Read from GitHub at ${stamp(data.generated_at)}; the workflow refreshes it every 20 minutes`;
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

  // Schema 3: a blocked issue may be blocked by what stops its pull request's merge (rule 4), where schema 2 knew
  // only the label. Schema 2: owner_pulls lists every pull request of the owner's with its ready flag, where schema 1
  // listed only the ready ones. Each page draws only its own schema, so neither takes the other's list for its own.
  function usable(data) {
    const autodev = data && data.autodev;
    return Boolean(data && data.schema === 3 && Array.isArray(data.waves) && data.issues && typeof data.issues === "object"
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
      if (!usable(data)) throw new Error("data.json does not have the shape this page reads (schema 3)");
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
  app.days = storedWindow();
  window.addEventListener("hashchange", () => render(true));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && app.route && app.route.view === "issue") location.hash = `#wave/${app.route.wave}`;
  });
  load();
  setInterval(load, REFRESH_MS);
  setInterval(renderChip, 60 * 1000);
})();
