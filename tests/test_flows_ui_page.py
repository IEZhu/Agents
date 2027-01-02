"""The flow editor page, run in Node against a stub DOM and fetch: sign-in, search, views, layout and sync."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
PAGE = ROOT / "src" / "daemon" / "flows_ui.html"
# The directory the harness's listing names for the workspace ws-1, which every action the page takes there names.
DRAWN = "d1" * 32


def run(scenario):
    completed = subprocess.run([NODE, str(ROOT / "tests" / "flows_ui_page_harness.mjs"),
                                str(ROOT / "src" / "daemon" / "flows_ui.html"), scenario],
                               capture_output=True, text=True, timeout=60, check=True)
    return json.loads(completed.stdout)


pytestmark = pytest.mark.skipif(NODE is None, reason="needs node")


def test_first_visit_signs_in_without_showing_the_sign_in_page():
    result = run("signs_in")
    assert result["posts"] == [{}]
    assert not result["signin_shown"] and not result["main_hidden"]


def test_concurrent_401s_share_one_attempt_and_are_retried():
    result = run("concurrent")
    assert result["concurrent_posts"] == 1
    assert result["answers"] == ["ok", "ok", "ok"]
    assert not result["signin_shown"]


def test_refused_sign_in_shows_the_command_once():
    result = run("refused")
    assert result["posts"] == [{}]
    assert result["signin_shown"] and result["main_hidden"]


def test_a_cookie_that_never_arrives_does_not_loop():
    result = run("cookie_lost")
    assert result["posts"] == [{}]
    assert result["signin_shown"]


def test_a_used_code_falls_back_to_automatic_sign_in():
    result = run("used_code")
    assert result["posts"] == [{"code": "used-code"}, {}]
    assert not result["signin_shown"] and not result["main_hidden"]


@pytest.fixture(scope="module")
def search():
    return run("search")


def test_search_matches_all_terms_case_insensitively_and_orders_name_matches_first(search):
    assert search["alpha"]["list"][1:] == ["Personal", "Alpha plan", "Personal", "Beta [in text]"]
    assert search["alpha"]["count"] == "2 of 3"
    assert search["and_terms"]["list"][1:] == ["Personal", "Alpha plan"]
    assert search["and_terms"]["count"] == "1 of 3"
    assert search["rules_logging"]["list"] == ["Rules (2/3 on)", "Logging style", "Security [in text]", "Third [in text]"]
    assert search["rules_logging"]["count"] == "3 of 3"
    assert search["rules_and"]["list"][1:] == ["Security [in text]", "Third [in text]"]


def test_empty_query_leaves_the_list_unchanged(search):
    assert search["cleared"] == search["initial"]
    assert search["initial"]["count"] == ""
    assert search["escape"]["query"] == "" and search["escape"]["count"] == ""
    assert search["escape"]["list"][1:] == ["Security", "Logging style", "Third"]


def test_flows_are_found_by_their_text_within_the_shown_category(search):
    assert search["needle_user"]["list"][1:] == ["github.com/o/r", "Repo flow [in text]"]
    assert search["needle_user"]["count"] == "1 of 3"
    assert search["needle_system"]["list"][1:] == ["Built-in", "Review [in text]"]
    assert search["needle_system"]["count"] == "1 of 1"
    assert search["none"]["list"][1:] == ["No matches"] and search["none"]["count"] == "0 of 3"


def test_queries_are_kept_per_tab(search):
    assert search["rules_query_empty"] == ""
    assert search["flows_query_kept"] == "user"
    assert search["rules_query_kept"] == "zzz"


def test_the_open_item_stays_open_while_filtered_out_and_scroll_is_kept(search):
    assert search["opened"] == {"title": "rule-a", "hidden": False}
    assert search["filtered_out"]["list"][1:] == ["No matches"]
    assert search["filtered_out"]["title"] == "rule-a" and not search["filtered_out"]["hidden"]
    assert search["scroll_kept"] == 120


def test_slash_focuses_the_search_box_except_while_typing(search):
    assert search["slash"] == {"prevented": True, "focused": 1, "typing_prevented": False}


def page_parts():
    html = PAGE.read_text(encoding="utf-8")
    script = re.search(r'<script nonce="\{\{NONCE\}\}">([\s\S]*?)</script>', html).group(1)
    style = re.search(r'<style nonce="\{\{NONCE\}\}">([\s\S]*?)</style>', html).group(1)
    return html, script, style


def test_only_the_list_and_the_detail_pane_scroll():
    html, _, style = page_parts()
    assert re.search(r"body \{[^}]*height: 100dvh[^}]*overflow: hidden", style)
    assert re.search(r"main \{[^}]*flex: 1[^}]*min-height: 0[^}]*overflow: hidden", style)
    assert re.search(r"#items \{[^}]*overflow-y: auto", style)
    assert re.search(r"main > section \{[^}]*overflow-y: auto", style)
    assert re.search(r"grid-template-rows: minmax\(0, 40%\) minmax\(0, 1fr\)", style)
    assert "vh" not in re.sub(r"100(d?)vh", "", style)  # no fixed viewport-height textareas
    assert html.index('id="search"') < html.index('id="items"')


# The open item's controls, moved from the row beside its title into the header (issue #163).
ITEM_CONTROLS = ("e-seg", "e-toc", "history", "toggle-upstream", "copy-user", "copy-repo", "delete", "save",
                 "c-seg", "c-toc", "c-toggle", "h-seg", "h-toc", "h-file", "m-seg", "m-toc", "m-store", "m-new")


def test_the_open_items_controls_sit_in_the_header_between_the_version_and_the_tabs():
    html, _, _ = page_parts()
    header = html[html.index("<header>"):html.index("</header>")]
    main = html[html.index('<main id="main">'):html.index("</main>")]
    group = re.search(r'<div id="item-actions"[^>]*>', header).group(0)
    assert 'role="group"' in group and re.search(r'aria-label="[^"]+"', group) and 'class="hidden"' in group
    start, end = header.index('id="item-actions"'), header.index('id="tabs"')
    assert header.index('id="version"') < start
    for name in ITEM_CONTROLS:
        assert html.count(f'id="{name}"') == 1, name
        assert start < header.index(f'id="{name}"') < end, name
        assert f'id="{name}"' not in main, name
    assert 'id="title"' in main and 'id="c-title"' in main  # the title stays above the document
    assert "primary" not in re.search(r'<button id="new"[^>]*>', html).group(0)
    assert "primary" in re.search(r'<button id="save"[^>]*>', html).group(0)


def css_rules(style):
    """The stylesheet as {media condition, "" at the top level: {selector: {property: value}}}."""
    text, rules, i = re.sub(r"/\*[\s\S]*?\*/", "", style), {}, 0

    def add(media, body):
        for selector, declarations in re.findall(r"([^{}]+)\{([^{}]*)\}", body):
            rule = rules.setdefault(media, {}).setdefault(" ".join(selector.split()), {})
            for declaration in declarations.split(";"):
                if ":" in declaration:
                    name, value = declaration.split(":", 1)
                    rule[name.strip()] = " ".join(value.split())

    while (at := text.find("@media", i)) >= 0:
        add("", text[i:at])
        start = text.index("{", at)
        depth, end = 1, start + 1
        while depth:
            depth += {"{": 1, "}": -1}.get(text[end], 0)
            end += 1
        add(" ".join(text[at + len("@media"):start].split()), text[start + 1:end - 1])
        i = end
    add("", text[i:])
    return rules


def test_the_group_goes_where_it_fits_as_measured_not_by_breakpoints():
    assert run("place") == {"on_pane": "tab", "past_corner": "inline", "after_version": "inline",
                            "too_wide": "row", "narrow": "stack"}
    # Opening a flow and resizing the window place the group again, on the group and on #main.
    assert run("ui_place") == {"opened": ["tab", "tab"], "inline": ["inline", "inline"], "row": ["row", "row"],
                               "stack": ["stack", "stack"], "back": ["tab", "tab"]}
    _, script, style = page_parts()
    # So do the buttons that change the group's width.
    assert re.search(r"view\.apply = \(\) => \{[\s\S]*?schedulePlacement\(\);", script)
    relabels = re.findall(r'\$\("toggle-upstream"\)\.textContent = "[^"]+";(\n\s*schedulePlacement\(\);)?', script)
    assert relabels == ["\n  schedulePlacement();", "\n  schedulePlacement();"], relabels
    css = css_rules(style)
    assert not [selector for media, rules in css.items() if media for selector in rules if "item-actions" in selector]


def test_the_header_gives_each_place_its_layout():
    css = css_rules(page_parts()[2])
    top = css[""]
    assert {"flex": "1 1 0", "min-width": "0", "justify-content": "flex-end"}.items() <= top["#item-actions"].items()
    assert top["#history"] == {"width": "8em"}
    assert top["#tabs"] == {"flex-wrap": "wrap"}
    assert top["#e-actions, #c-actions, #h-actions, #m-actions"]["flex-wrap"] == "nowrap"  # measured on one line
    # Labels never wrap, so the group cannot shrink below the width it needs while it is measured.
    assert top["#item-actions button, #item-actions select"] == {"padding": "4px 6px", "white-space": "nowrap"}
    # In its own row a tab starts right of the pane's rounded corner and of its own joint: on the
    # pane's straight top edge.
    assert top[":root"]["--tab-start"] == "calc(var(--list-width) + var(--edge) + var(--r-block) + var(--r-joint))"
    place = '#item-actions[data-place="{}"]'.format
    assert top[place("inline")] == {"justify-content": "flex-start", "margin-bottom": "4px"}
    assert top[f'{place("row")}, {place("stack")}'] == {"order": "1", "flex-basis": "100%"}
    assert top[place("row")] == {"margin-left": "var(--tab-start)"}
    assert top[place("stack")] == {"margin": "4px 0"}
    assert top[f'{place("row")} + #tabs, {place("stack")} + #tabs'] == {"border-left": "0", "padding-left": "0"}
    assert top[f'{place("row")} > div, {place("stack")} > div'] == {"flex-wrap": "wrap"}
    # After the version, or with the list between, the tab keeps the tint but is not joined.
    assert top[f'{place("inline")} > div, {place("stack")} > div'] == {"padding-bottom": "8px",
                                                                       "border-radius": "var(--r-tab)"}
    joints = ", ".join(f"{place(name)} > div::{side}" for name in ("inline", "stack") for side in ("before", "after"))
    assert top[f'{joints}, {place("row")} > div::after'] == {"display": "none"}
    # In its own row the tab continues the pane's right edge.
    assert top['#main[data-place="row"] > #editor, #main[data-place="row"] > #component, #main[data-place="row"] > #hist, '
               '#main[data-place="row"] > #mem'] == {
        "border-top-right-radius": "0"}


# The open item's group ends at the divider and is the tab of its pane (issue #186).
def test_the_group_ends_at_the_divider_as_the_tab_of_the_items_pane():
    css = css_rules(page_parts()[2])
    top = css[""]
    assert top["#item-actions:not(.hidden) + #tabs"] == {"border-left": "1px solid var(--line)", "padding-left": "8px"}
    tab = top["#e-actions, #c-actions, #h-actions, #m-actions"]
    assert {"justify-content": "flex-end", "background": "var(--tint)",
            "border-radius": "var(--r-tab) var(--r-tab) 0 0"}.items() <= tab.items()
    # The tab's padding matches the other header items' margins: it reaches down to the pane where they
    # leave the gap to the panels, and the header keeps its height when an item opens or closes.
    assert tab["padding"] == "8px 8px var(--edge)" and top["header > *"]["margin"] == "8px 0 var(--edge)"
    assert top["#item-actions"]["margin"] == "0" and top["main"]["padding"] == "0 var(--edge) var(--edge)"
    # Only the tab, its joints and the open item's pane are tinted: the version, the section tabs,
    # New flow, the list, the welcome pane and the sign-in screen keep the normal colors. On the Work
    # map the open item is the selected node: its card and its panel take the same tint.
    tinted = {selector for media in css.values() for selector, rule in media.items()
              if any("var(--tint)" in value for value in rule.values())}
    assert tinted == {"#e-actions, #c-actions, #h-actions, #m-actions",
                      "#e-actions::before, #c-actions::before, #h-actions::before, #m-actions::before",
                      "#e-actions::after, #c-actions::after, #h-actions::after, #m-actions::after",
                      "#editor, #component, #hist, #mem", '.wm-node[aria-pressed="true"]', ".wm-detail"}
    # Forced colors replace the tint and the bars; an outline keeps the shapes.
    assert top["nav, main > section, #e-actions, #c-actions, #h-actions, #m-actions, .list-tabs button.active::after"] == {
        "outline": "1px solid transparent", "outline-offset": "-1px"}
    # In the narrow layout the list sits between the header and the pane, and wrapped header rows
    # stay close; the "stack" place shapes the tab.
    narrow = css["(max-width: 760px)"]
    assert narrow["header > *"] == {"margin": "4px 0"}
    assert narrow["main"]["padding-top"] == "8px"


def test_the_list_starts_as_far_below_the_search_field_as_the_field_starts_below_the_panel_top():
    top = css_rules(page_parts()[2])[""]
    assert top[".search"] == {"flex": "none", "position": "relative", "padding": "11px 11px 0"}
    assert top["#items"]["padding"] == "11px"
    # The match count sits at the field's right end instead of reserving a row under it.
    assert {"position": "absolute", "top": "11px", "bottom": "0"}.items() <= top["#search-count"].items()
    assert top[".search input"]["padding-right"] == "6em"
    # User and System are tabs, not buttons: no frame, and a bar under the shown one.
    assert top[".search:has(#search-count:empty) input"] == {"padding-right": "8px"}  # room only while it shows
    assert top["#search::-webkit-search-cancel-button"] == {"display": "none"}  # Esc clears instead
    html, script, _ = page_parts()
    assert re.search(r'<div class="search">\s*<input type="search" id="search"[^>]*>\s*<span id="search-count"', html)
    # User and System are tabs, not buttons: no frame, and a bar under the shown one.
    assert {"position": "relative", "border": "0", "background": "none"}.items() <= top[".list-tabs button"].items()
    assert "margin-top" not in top[".list-tabs"] and top[".list-tabs"]["margin-bottom"] == "8px"
    assert top[".list-tabs button.active::after"]["background"] == "var(--accent)"
    assert 'seg.className = "list-tabs"' in script


def test_every_corner_radius_is_a_token_and_no_two_tokens_share_a_value():
    _, _, style = page_parts()
    tokens = dict(re.findall(r"--(r-[a-z-]+): ([^;]+);", re.search(r":root \{([^}]*)\}", style).group(1)))
    assert len(tokens) >= 15
    assert len(set(tokens.values())) == len(tokens), tokens
    declarations = re.findall(r"(border(?:-[a-z]+)*-radius): ([^;}]+)", style)
    assert len(declarations) >= 15
    # The Work map scales its radii with the zoom: a token times --k, or less a space step where a
    # control sits inside a rounded box; its card's own --r is such a product. Discs are circles.
    scale = {"k", "s2", "r"}
    assert re.search(r"--r: calc\(var\(--r-node\) \* var\(--k\)\)", style)
    for name, value in declarations:
        value = value.replace("!important", "").strip()
        if value in ("50%", "inherit"):
            continue
        for token, other in re.findall(r"var\(--([a-z0-9-]+)\)|([^\s*()+-]+)", value.replace("calc(", "(")):
            assert token in tokens or token in scale or other == "0", (name, value)  # 0 where a tab joins its pane


def _contrast(first, second):
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
    light, dark = sorted((luminance(first), luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def _dark_blocks(style):
    """The dark theme twice: for the system setting unless the page is set to light, and for the
    page set to dark with the header's theme switch."""
    system = re.search(r'@media \(prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme="light"\]\) \{([^}]*)\}', style)
    chosen = re.search(r':root\[data-theme="dark"\] \{([^}]*)\}', style)
    return system.group(1), chosen.group(1)


def test_the_dark_theme_follows_the_system_or_the_switch_with_one_set_of_values():
    html, script, style = page_parts()
    system, chosen = _dark_blocks(style)
    assert " ".join(system.split()) == " ".join(chosen.split())
    assert "color-scheme: dark;" in system and "color-scheme: light;" in re.search(r":root \{([^}]*)\}", style).group(1)
    assert re.search(r'<div class="seg" id="theme" role="group" aria-label="Theme">', html)
    assert 'const WM_THEME_KEY = "agents-core.theme";' in script


def test_text_on_the_tint_keeps_a_contrast_of_at_least_4_5_in_both_themes():
    _, _, style = page_parts()
    themes = [re.search(r":root \{([^}]*)\}", style).group(1), _dark_blocks(style)[0]]
    for theme in themes:
        colors = dict(re.findall(r"--([a-z-]+): (#[0-9a-f]{6})", theme))
        for name in ("text", "muted"):
            assert _contrast(colors[name], colors["tint"]) >= 4.5, (name, colors[name], colors["tint"])


@pytest.fixture(scope="module")
def panes():
    return run("ui_panes")


def test_the_header_shows_the_controls_of_the_open_item_only(panes):
    welcome = {"shown": ["welcome"], "group": False, "e_actions": False, "c_actions": False}
    flow = {"shown": ["editor"], "group": True, "pane": "editor", "e_actions": True, "c_actions": False}
    rule = {"shown": ["component"], "group": True, "pane": "component", "e_actions": False, "c_actions": True}
    assert panes["start"] == {**welcome, "pane": None}
    assert panes["flow"] == flow
    assert panes["rules"] == {**welcome, "pane": "welcome"}
    assert panes["rule"] == {**rule, "title": "skill-a"}
    assert panes["switched"] == 1
    assert (panes["flow_described_by"], panes["rule_described_by"]) == ("title", "c-title")  # the item's name
    assert panes["back_to_flows"] == {**welcome, "pane": "welcome"}
    assert panes["deleted"] == {**welcome, "pane": "welcome", "deletes": 1}


def test_a_delete_that_answers_late_closes_only_the_deleted_flow(panes):
    assert panes["late_delete_same_flow"] == {"shown": ["welcome"], "group": False, "pane": "welcome",
                                              "e_actions": False, "c_actions": False}
    assert panes["late_delete_other_flow"] == {"shown": ["editor"], "group": True, "pane": "editor",
                                               "e_actions": True, "c_actions": False, "title": "plain"}
    assert panes["late_delete_rule"] == {"shown": ["component"], "group": True, "pane": "component", "e_actions": False,
                                         "c_actions": True, "title": "skill-a",
                                         "deletes": ["user:doc", "user:doc", "user:doc", "user:plain"]}


def test_a_flow_that_loads_after_sign_in_was_lost_shows_no_controls():
    result = run("ui_signout")
    assert result["signed_out"] == {"signin": True, "main_hidden": True}
    assert result["late"]["title"] == "doc"  # the late response did arrive and was applied
    assert result["late"]["group"] is False and result["after"]["group"] is False


@pytest.fixture(scope="module")
def versions():
    return run("ui_history")


def test_a_flow_shows_its_text_before_its_versions_arrive(versions):
    """#371: the version list is a separate request after the text; computing it never delays opening."""
    loading = versions["while_loading"]
    assert loading["title"] == "doc" and loading["content"].startswith("---\npersona: tester")
    assert loading["panes"]["shown"] == ["editor"]
    assert loading["flow_get_first"]
    assert loading["history_request"] == "/ui/api/flow/history?id=user%3Adoc"
    assert loading["head"] == "History…" and loading["disabled"] and loading["options"] == []
    assert loading["busy"] == "true" and loading["head_title"] is None


def test_the_versions_fill_the_list_and_open_an_old_version(versions):
    assert versions["loaded"] == {"head": "History (2)", "disabled": False, "busy": None, "head_title": None, "options": [
        ["git-bbbbb", "2026-10-02 09:30:00 UTC (deleted)"], ["git-aaaaa", "2026-10-01 10:00:00 UTC"]]}
    opened = versions["version"]
    assert opened["request"] == "/ui/api/flow?id=user%3Adoc&version=git-" + "a" * 40
    assert opened["content"] == "# Old aaaaa\n" and opened["select_value"] == ""
    assert opened["notice"].startswith("Loaded version git-" + "a" * 40)


def test_a_late_version_list_does_not_replace_the_open_flows(versions):
    assert versions["other_flow"] == {"title": "plain", "head": "No history", "disabled": True, "options": [],
                                      "busy": None, "head_title": None}
    assert versions["late_answer"] == versions["other_flow"]


def test_a_save_keeps_the_newer_version_list_when_the_older_answers_last(versions):
    """A save reopens the flow; the list asked before it must not replace the one asked after it."""
    assert versions["saved_requests"] == {"pending": 2, "put": "user:doc"}
    newer = {"title": "doc", "head": "History (3)", "disabled": False, "busy": None, "head_title": None, "options": [
        ["git-ccccc", "2026-10-03 08:00:00 UTC"], ["git-bbbbb", "2026-10-02 09:30:00 UTC (deleted)"],
        ["git-aaaaa", "2026-10-01 10:00:00 UTC"]]}
    assert versions["saved"] == newer
    assert versions["saved_late"] == newer


def test_a_builtin_flow_asks_for_no_versions(versions):
    empty = {"title": "review", "head": "No history", "disabled": True, "options": [], "busy": None, "head_title": None}
    assert versions["builtin"] == {**empty, "asked": []}
    assert versions["builtin_late"] == empty  # the list of the flow left meanwhile stays out


def test_an_unreadable_version_list_leaves_the_text_usable(versions):
    """The reason is on the list's head, with how to retry; the text stays editable."""
    assert versions["failed"] == {"title": "doc", "head": "History unavailable", "disabled": True, "options": [],
                                  "busy": None, "head_title": "flow_history: Git failed. Reopen the flow to try again.",
                                  "content": versions["while_loading"]["content"], "read_only": False}


def test_the_page_keeps_its_content_security_policy():
    html, script, _ = page_parts()
    assert not re.search(r"\son[a-z]+\s*=", html)
    assert not re.search(r"(src|href)=[\"']https?:", html)
    assert "<style nonce" in html and html.count("{{NONCE}}") == 2
    completed = subprocess.run([NODE, "--check", "-"], input=script, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


def test_a_scope_prefix_is_not_part_of_the_name(search):
    assert search["prefix"]["list"][1:] == ["No matches"]


def test_a_new_query_starts_at_the_top_of_the_list(search):
    assert search["scroll_on_query"] == 0


def test_typing_while_a_tab_loads_does_not_render_stale_data(search):
    assert search["while_loading"] == {"list": ["Loading…"], "count": "", "query": "sec"}
    assert search["after_loading"]["list"][0] == "Skills (2/3 on)"
    assert search["after_loading"]["count"] == "3 of 3"


def test_name_matches_of_every_group_come_before_text_only_matches(search):
    assert search["global_order"]["list"][1:] == ["github.com/o/r", "Repo flow", "Personal", "Beta [in text]"]
    assert search["global_order"]["count"] == "2 of 3"


def test_an_empty_search_shows_one_empty_state(search):
    assert search["system_none"]["list"][1:] == ["No matches"]


# --- Markdown view -----------------------------------------------------------------------

def render(text):
    completed = subprocess.run([NODE, str(ROOT / "tests" / "flows_ui_page_harness.mjs"), str(PAGE), "render"],
                               input=text, capture_output=True, text=True, timeout=60, check=True)
    return json.loads(completed.stdout)


def html_of(text):
    return render(text)["html"]


def test_headings_paragraphs_and_inline_formatting_are_rendered():
    assert html_of("# Title\n\nHello **bold**, *it*, _it2_, ~~gone~~, ***both*** and `code`.\n") == (
        '<h1 id="md-title">Title</h1><p>Hello <strong>bold</strong>, <em>it</em>, <em>it2</em>, <del>gone</del>, '
        "<strong><em>both</em></strong> and <code>code</code>.</p>")
    assert html_of("Title\n=====\n\nSub\n---\n") == '<h1 id="md-title">Title</h1><h2 id="md-sub">Sub</h2>'
    assert "<em>" not in html_of("snake_case_name and 2 * 3 * 4")
    assert html_of("line one  \nline two\\\nline three\nsoft") == "<p>line one<br>line two<br>line three soft</p>"


def test_lists_nest_and_carry_task_items():
    assert html_of("- a\n  - b\n- c\n") == "<ul><li><p>a</p><ul><li><p>b</p></li></ul></li><li><p>c</p></li></ul>"
    assert html_of("1. one\n   - nested\n2. two\n") == (
        "<ol><li><p>one</p><ul><li><p>nested</p></li></ul></li><li><p>two</p></li></ol>")
    assert html_of('3. three\n') == '<ol start="3"><li><p>three</p></li></ol>'
    tasks = html_of("- [ ] open\n- [x] done\n")
    assert 'class="md-task"' in tasks and "☐ open" in tasks and "☑ done" in tasks
    assert html_of("- a\nlazy continuation\n") == "<ul><li><p>a lazy continuation</p></li></ul>"


def test_code_quotes_rules_and_tables_are_rendered():
    assert html_of("```js\nlet a = <b>;\n  indented\n```\n") == "<pre><code>let a = &lt;b&gt;;\n  indented</code></pre>"
    assert html_of("    indented code\n") == "<pre><code>indented code</code></pre>"
    assert html_of("> quoted **x**\n> more\n\n---\n") == "<blockquote><p>quoted <strong>x</strong> more</p></blockquote><hr>"
    table = html_of("| a | b | c |\n|:--|:-:|--:|\n| 1 | 2 | 3 |\n| x \\| y |\n")
    assert table == (
        '<div class="md-table"><table><thead><tr><th>a</th><th class="md-center">b</th><th class="md-right">c</th></tr></thead>'
        '<tbody><tr><td>1</td><td class="md-center">2</td><td class="md-right">3</td></tr>'
        '<tr><td>x | y</td><td class="md-center"></td><td class="md-right"></td></tr></tbody></table></div>')
    assert "<table>" not in html_of("a | b\n---\n")  # one delimiter cell for two header cells


def test_only_http_and_anchor_links_become_links():
    html = html_of("[ok](https://example.com/a?b=1) [here](#My-Heading) <https://auto.example> https://bare.example/x.\n")
    assert '<a href="https://example.com/a?b=1" target="_blank" rel="noopener noreferrer">ok</a>' in html
    assert '<a href="#My-Heading">here</a>' in html
    assert '<a href="https://auto.example" target="_blank" rel="noopener noreferrer">https://auto.example</a>' in html
    assert 'href="https://bare.example/x"' in html and html.endswith(".</p>")
    for hostile in ("javascript:alert(1)", "data:text/html,x", "vbscript:x", "file:///etc/passwd", "../other.md", "//evil.example"):
        rendered = html_of(f"[label]({hostile})")
        assert "<a" not in rendered and "href" not in rendered and "label" in rendered, hostile
    assert "<img" not in html_of("![alt text](https://example.com/p.png)") and "alt text" in html_of("![alt text](x.png)")


def test_html_in_documents_stays_inert_text():
    hostile = '<script>alert(1)</script> <img src=x onerror=alert(1)> **<b onclick="x">b</b>**'
    html = html_of(f"# {hostile}\n\n{hostile}\n\n- {hostile}\n\n> {hostile}\n\n| {hostile} |\n|---|\n| {hostile} |\n\n`{hostile}`\n")
    for tag in ("<script", "<img", "<b ", "<b>"):
        assert tag not in html, tag
    assert "&lt;script&gt;" in html
    attrs = re.findall(r"<[a-z0-9]+ ([^>]*)>", html)
    assert all(not re.search(r"\bon[a-z]+=", a) for a in attrs)


def test_frontmatter_is_a_collapsed_metadata_section_not_body_text():
    result = render("---\npersona: tester\nflow: x\n---\n# Doc\n")
    assert result["meta"] == "persona: tester\nflow: x"
    assert result["html"] == ('<details class="md-meta"><summary>Metadata</summary><pre>persona: tester\nflow: x</pre></details>'
                              '<h1 id="md-doc">Doc</h1>')
    assert render("---\nnot meta\n---\n")["meta"] is None  # a rule, text and a rule


def test_heading_ids_are_prefixed_and_unique():
    result = render("# A b\n\n## Same\n\n## Same\n\n### Same?\n\n## Тест\n")
    assert [h["id"] for h in result["headings"]] == ["md-a-b", "md-same", "md-same-1", "md-same-2", "md-тест"]
    assert [h["level"] for h in result["headings"]] == [1, 2, 2, 3, 2]


def test_the_page_script_never_writes_markup_strings():
    _, script, _ = page_parts()
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\.cssText|setAttribute\(\s*[\"']style", script)
    assert not re.search(r"\.style\.\w+\s*=", script)


def test_real_documents_render_with_a_table_of_contents():
    flows = ROOT / "flows"
    for name in ("pr-review.md", "issue-agent.md"):
        result = render((flows / name).read_text(encoding="utf-8"))
        assert len(result["headings"]) >= 5, name
        assert "<script" not in result["html"]
    skill = next((ROOT / "agents").glob("*/skills/*.md"), None) or next((ROOT / "skills").rglob("*.md"), None)
    if skill:
        assert render(skill.read_text(encoding="utf-8"))["html"]


@pytest.fixture(scope="module")
def ui():
    return run("ui")


def test_a_flow_opens_rendered_with_a_table_of_contents(ui):
    opened = ui["opened"]
    assert opened["panes_hidden"] and not opened["hidden"] and opened["seg"] == [True, False]
    assert opened["toc"] == ["md-toc-item md-l1:Doc", "md-toc-item md-l2:One", "md-toc-item md-l2:Two"]
    assert not opened["toc_hidden"] and not opened["toc_button_hidden"]
    assert opened["html"].startswith('<details class="md-meta">') and "persona: tester" in opened["html"]


def test_a_contents_entry_scrolls_to_its_heading(ui):
    assert ui["heading_scrolled"] == [1, 0]


def test_the_contents_can_be_hidden_revealed_and_the_choice_is_remembered(ui):
    assert ui["hidden"]["toc_hidden"] and ui["hidden"]["hide_label"] == "Keep open"
    assert ui["hidden"]["stored"] == [["agents-ui-toc-hidden", "1"]]
    assert ui["remembered"]["toc_hidden"]  # another document keeps the choice
    assert not ui["revealed"]["toc_hidden"] and ui["revealed"]["stored"] == [["agents-ui-toc-hidden", "0"]]


def test_a_document_without_headings_has_no_contents(ui):
    assert ui["plain"]["no_toc"] and ui["plain"]["toc"] == [] and ui["plain"]["toc_button_hidden"]
    assert ui["plain"]["html"] == "<p>just text, no headings</p>"


def test_source_shows_the_textarea_and_rendered_shows_unsaved_edits(ui):
    assert ui["source"] == {"panes_hidden": False, "view_hidden": True, "seg": [False, True]}
    assert ui["edited"]["html"].startswith('<h1 id="md-changed">Changed</h1>')
    assert "&lt;b&gt;x&lt;/b&gt;" in ui["edited"]["html"]
    assert ui["dirty_save_disabled"] is False and ui["edited"]["save_disabled"] is False


def test_saving_from_source_keeps_the_text_the_revision_and_the_view(ui):
    assert ui["put"] == {"id": "user:doc", "content": "# Changed\n\n## Fresh\n\n<b>x</b>\n", "scope": "user",
                         "override": False, "expected_revision": "rev1"}
    assert ui["after_save"] == {"panes_hidden": False, "save_disabled": True, "content": "# Changed\n\n## Fresh\n\n<b>x</b>\n"}


def test_a_save_conflict_still_shows_both_texts_in_source(ui):
    conflict = ui["conflict"]
    assert not conflict["panes_hidden"] and not conflict["side_hidden"]
    assert "changed elsewhere" in conflict["notice"] and conflict["content"] == "# Mine\n"
    assert conflict["save_disabled"] is False


def test_a_component_body_is_rendered_with_source_on_demand(ui):
    skill = ui["skill"]
    assert skill["toc"] == ["md-toc-item md-l1:Skill A", "md-toc-item md-l2:Use"] and skill["source_hidden"]
    assert "&lt;script&gt;x&lt;/script&gt;" in skill["html"] and "<script" not in skill["html"]
    assert ui["skill_source"] == {"view_hidden": True, "source_hidden": False}


def test_user_rule_toggle_uses_displayed_revision_and_reloads_a_conflict():
    result = run("ui_user_rule_toggle")
    first = {"kind": "rules", "id": "user:team", "enabled": True, "expected_revision": "r1"}
    assert result["conflict"] == {
        "puts": [first], "alerts": ["rule_conflict: stale revision"], "enabled": False,
        "displayed": {"body": "Accepted B", "revision": "r2"},
    }
    assert result["retry"] == {"puts": [first, {**first, "expected_revision": "r2"}], "enabled": True}


def test_the_mandatory_rule_has_no_switch_and_loads_with_any_choice():
    result = run("ui_mandatory_rule")
    assert result["rule"] == {
        "disabled": True, "label": "Always on", "writes": [], "notice_hidden": True,
        "warning": "This rule has no switch: every bundle and every worker package carries it."}
    assert result["option"] == ["human-decides (always loads)", "human-decides", True]  # not to be chosen or left out
    assert result["summary"] == "code_reviewer · skills none, rules none chosen"


def test_damaged_user_rule_is_visible_but_cannot_be_toggled():
    result = run("ui_user_rule_error")
    assert result["damaged"] == {"disabled": True, "writes": [], "body": "",
                                  "description": "rule_invalid: corrupt subscription"}
    assert result["recovered"] == {"disabled": False, "body": "Repaired guidance"}


@pytest.mark.parametrize("scenario, first_hidden, after_header_button, stored", [
    ("ui_narrow", True, False, [["agents-ui-toc-hidden", "0"]]),
    ("ui_narrow_stored", False, True, [["agents-ui-toc-hidden", "1"]]),
    ("ui_nostorage", False, True, []),
])
def test_contents_default_to_hidden_on_narrow_screens_and_survive_missing_storage(scenario, first_hidden, after_header_button, stored):
    result = run(scenario)
    assert result["opened"]["toc_hidden"] is first_hidden
    assert result["after_header_button"]["toc_hidden"] is after_header_button
    assert result["stored_after"] == stored


def test_the_contents_styles_hide_with_classes_and_reveal_on_hover():
    _, _, style = page_parts()
    hover = r"\.mdview\.toc-hidden:not\(\.toc-dismissed\) "
    assert re.search(hover + r"\.md-edge:hover ~ \.md-toc[^{]*\{[^}]*transform: none", style)
    assert re.search(hover + r"\.md-toc:hover[^{]*\{[^}]*transform: none", style)
    assert not re.search(r"\.mdview\.toc-hidden \.md-(edge|toc):hover", style)  # every hover reveal yields to a dismissal
    assert re.search(r"\.mdview\.toc-hidden \.md-toc:focus-within[^{]*\{[^}]*transform: none", style)  # focus does not
    assert re.search(r"\.mdview \{[^}]*flex: 1[^}]*overflow: hidden", style)
    assert re.search(r"\.md-toc, \.md \{[^}]*overflow-y: auto", style)
    assert re.search(r"@media \(max-width: 760px\) \{[^@]*\.mdview \{[^}]*minmax\(0, 35%\)", style)


def test_hostile_or_huge_input_neither_crashes_nor_stalls():
    deep = render("- " * 3000 + "x")  # nesting is capped; the rest is shown as text
    assert "<pre>" in deep["html"] and "x" in deep["html"]
    assert "<pre>" in render("1. - > " * 900 + "x")["html"]
    for hostile in ("_a " * 20000, "**a " * 20000, "[a " * 20000, "*a " * 20000):
        assert render(hostile)["html"].startswith("<p>")  # the harness call has a 60 s timeout
    many = render("# a\n" * 5000)
    assert many["headings"][-1]["id"] == "md-a-4999" and len({h["id"] for h in many["headings"]}) == 5000


def test_empty_headings_and_a_byte_order_mark():
    assert render("#\n\n# Real\n")["headings"][0]["text"] == ""
    assert render("\ufeff---\npersona: x\n---\n# T\n")["meta"] is None  # the server needs `---` first


def test_heading_text_and_ids_drop_underscore_emphasis_but_keep_snake_case():
    result = render("# _Title_ and __bold__\n\n## my_snake_case word\n")
    assert [h["text"] for h in result["headings"]] == ["Title and bold", "my_snake_case word"]
    assert [h["id"] for h in result["headings"]] == ["md-title-and-bold", "md-my_snake_case-word"]


def test_heading_text_follows_what_the_heading_shows():
    result = render("# 2 * 3 * 4\n\n# <https://x.test>\n\n# `a_b` and *em* [link](https://y.test)\n")
    assert [h["text"] for h in result["headings"]] == ["2 * 3 * 4", "https://x.test", "a_b and em link"]
    assert result["headings"][0]["id"] == "md-2-3-4"


def test_an_existing_personal_copy_opens_in_source():
    _, script, _ = page_parts()
    assert 'openFlow(existing.id, null, undefined, "source")' in script


def test_bare_urls_with_many_closing_parentheses_stay_linear():
    html = html_of("see https://x.test/a(b)" + ")" * 60000 + " end")
    assert 'href="https://x.test/a(b)"' in html and html.endswith(")" * 60000 + " end</p>")


def test_hiding_the_contents_moves_focus_to_the_header_button(ui):
    assert ui["hidden"]["focus_moved"] == 1


def test_hiding_from_the_panel_waits_for_a_new_hover_to_reveal_it(ui):
    assert ui["opened"]["dismissed"] is False and ui["hidden"]["dismissed"] is True
    assert ui["dismissal"] == {
        "over_panel": True, "over_document": False, "hidden_again": True,
        "kept_open": {"toc_hidden": False, "dismissed": False},  # pinning ends a dismissal the pointer never ended
        "header_hidden": {"toc_hidden": True, "dismissed": False},  # the pointer is on the header, not on the panel
    }
    assert ui["skill_dismissal"] == {"toc_hidden": True, "dismissed": True, "over_panel": True, "over_edge": False}


def test_image_alt_text_with_many_unmatched_openers_stays_fast():
    html = html_of("![" + "_a " * 20000 + "](x.png) and ![alt *em*](y.png)")
    assert html.startswith("<p>")  # past the work budget the later image may stay literal


def test_a_long_code_span_with_a_leading_space_stays_fast():
    assert html_of("` " + "x " * 30000 + "y`").startswith("<p><code>")
    assert html_of("` a `") == "<p><code>a</code></p>"


def test_atx_headings_and_whitespace_heavy_lines_stay_fast():
    assert html_of("# a" + " " * 60000 + "x").startswith("<h1")
    assert [h["text"] for h in render("# Title ##\n\n## C#\n\n### x #y\n\n#\n\n####### no\n")["headings"]] == ["Title", "C#", "x #y", ""]
    for hostile in ("-" + " " * 60000 + "x", "| a |\n|" + "- " * 20000, "a" + " " * 60000 + "\n=="):
        render(hostile)  # the harness call has a 60 s timeout


def test_frontmatter_follows_the_server_contract():
    assert render('---\n"quoted key": 1\n---\n# T\n')["meta"] == '"quoted key": 1'
    assert render("---\n# comment\n  indented: 1\n---\n")["meta"] == "# comment\n  indented: 1"
    assert render("---\npersona: x\n...\n# T\n")["meta"] is None  # `...` does not close it
    assert render("---\n- a\n- b\n---\n")["meta"] is None  # a list is not a mapping
    assert render("---\nplain text\n---\n")["meta"] is None


def test_many_short_lines_in_one_paragraph_stay_linear():
    html = html_of("a\n" * 40000)
    assert html.startswith("<p>a a a") and html_of("x  \ny") == "<p>x<br>y</p>"


def test_unmatched_backticks_in_link_labels_and_emphasis_stay_fast():
    for hostile in ("[" + "` " * 20000 + "](https://x.test)", "[a`](b) " * 8000, "*" + "`a" * 20000 + "*",
                    "".join("`" * n + " " for n in range(1, 400))):
        assert render(hostile)["html"].startswith("<p>")  # the harness call has a 60 s timeout
    assert html_of("[`a`](https://x.test)") == '<p><a href="https://x.test" target="_blank" rel="noopener noreferrer"><code>a</code></a></p>'


def test_a_long_unmatched_backtick_run_in_a_link_label_is_skipped_whole():
    assert render("[" + "`" * 50000 + "](https://x.test) tail")["html"].startswith("<p>")


def test_image_alt_text_keeps_literal_punctuation_and_drops_real_markers():
    assert html_of("![2 * 3 and ~home~](x.png)") == "<p>2 * 3 and ~home~</p>"
    assert html_of("![alt *em* `code`](y.png)") == "<p>alt em code</p>"
def test_a_persona_save_cannot_cancel_a_navigation_that_is_still_loading():
    steps = run("persona_race")
    assert steps["opened"] == {"title": "Alpha", "save_disabled": False, "reset_disabled": True}
    assert steps["saving"]["save_disabled"] and steps["saving"]["reset_disabled"]
    # The stale save answered while Beta loads: actions stay disabled, Alpha is not restored.
    assert steps["stale_save_answered"] == {"title": "Alpha", "save_disabled": True, "reset_disabled": True}
    assert steps["after_navigation"] == {"title": "Beta", "save_disabled": False, "reset_disabled": True}


# --- Agents tab ----------------------------------------------------------------------------

@pytest.fixture(scope="module")
def agents():
    return run("agents")


def test_the_agents_tab_comes_right_after_flows():
    html, _, _ = page_parts()
    assert re.findall(r'<button data-tab="([a-z]+)"[^>]*>([A-Za-z]+)</button>', html) == [
        ("flows", "Flows"), ("agents", "Agents"), ("rules", "Rules"), ("skills", "Skills"), ("implants", "Implants"),
        ("history", "History"), ("memory", "Memory"), ("decisions", "Decisions")]


def test_the_agents_tab_lists_display_names_with_their_roles_in_id_order(agents):
    listed = agents["list"]
    assert listed["list"] == ["Agents (3)", "Alpha Agent", "Beta Agent", "Gamma Agent"]
    assert listed["roles"] == ["Plans releases", "Draws screens", "gamma_agent"]  # the ID when the role is empty
    assert listed["new_hidden"] is True


def test_agents_are_found_by_a_routing_keyword_in_text_and_by_name(agents):
    assert agents["keyword"] == {"list": ["Agents (3)", "Beta Agent [in text]"], "count": "1 of 3", "query": "wireframe"}
    assert agents["rules_query"] == "" and agents["query_kept"] == agents["keyword"]
    assert agents["by_name"] == {"list": ["Agents (3)", "Gamma Agent"], "count": "1 of 3", "query": "gamma_agent"}


def test_an_agent_shows_its_facts_and_prompt_without_a_switch(agents):
    alpha = agents["alpha"]
    assert (alpha["title"], alpha["meta"], alpha["description"]) == ("Alpha Agent", "alpha_agent", "Plans releases")
    assert alpha["facts"] == [["Tone", "Calm"], ["Trigger command", "/alpha"], ["Aliases", "/old_alpha, /legacy_alpha"],
                              ["Routing keywords", "release"], ["Core skills", "skill-a"],
                              ["Capable skills", "skill-b, skill-c"], ["Preferred implants", "implant-x"]]
    assert alpha["tags"] == ["dt", "dd"]
    assert alpha["hidden"] == {"toggle": True, "notice": True, "warning": True, "facts": False}
    view = alpha["view"]
    assert view["toc"] == ["md-toc-item md-l1:Identity", "md-toc-item md-l1:Protocol"] and not view["hidden"]
    assert view["html"].startswith('<h2 id="md-identity">')  # no Metadata block: the body has no frontmatter
    assert "&lt;script&gt;x&lt;/script&gt;" in view["html"] and "<script" not in view["html"]
    assert alpha["source_hidden"] and alpha["body"] == "## Identity\n\nAlpha body <script>x</script>\n\n## Protocol\n\nSteps\n"
    assert agents["alpha_source"] == {"view_hidden": True, "source_hidden": False}
    assert agents["component_writes"] == []  # the hidden switch does nothing for an agent


def test_rows_without_a_value_are_left_out(agents):
    gamma = agents["gamma"]
    assert gamma["facts"] == [["Tone", "Dry"], ["Trigger command", "/gamma"]]  # no Aliases, keywords or skills
    assert gamma["description"] == "" and gamma["view"]["no_toc"]


def test_another_tab_shows_its_switch_and_notice_again_and_hides_the_facts(agents):
    skill = agents["skill"]
    assert (skill["title"], skill["meta"]) == ("skill-a", "declared by alpha_agent (core)")
    assert skill["hidden"] == {"toggle": False, "notice": False, "warning": False, "facts": True}


def test_the_persona_picker_keeps_the_short_agent_listing(agents):
    assert agents["agent_requests"] == ["/ui/api/agents?with_content=1", "/ui/api/agents?with_content=1", "/ui/api/agents"]
    assert agents["persona_options"] == ["Alpha Agent (alpha_agent) = alpha_agent", "Beta Agent (beta_agent) = beta_agent",
                                         "Gamma Agent (gamma_agent) = gamma_agent"]


def test_an_open_agent_has_its_view_controls_in_the_header_without_a_switch(agents):
    assert agents["list"]["header"] == {"shown": ["welcome"], "group": False, "pane": "welcome",
                                        "e_actions": False, "c_actions": False}
    assert agents["alpha"]["header"] == {"shown": ["component"], "group": True, "pane": "component", "e_actions": False,
                                         "c_actions": True, "seg": ["Rendered", "Source"], "toc": True}
    assert agents["alpha"]["hidden"]["toggle"]  # the switch shares the group and stays hidden for an agent


# --- library sync (#170): the header chip, the Sync page, its wizard and the editor's notice ---

def run_sync(scenario):
    """A sync scenario; times print in UTC, so "14:05" means 14:05Z."""
    completed = subprocess.run([NODE, str(ROOT / "tests" / "flows_ui_page_harness.mjs"), str(PAGE), scenario],
                               capture_output=True, text=True, timeout=60, check=True,
                               env={**os.environ, "TZ": "UTC"})
    return json.loads(completed.stdout)


def test_the_chip_says_the_state_in_words():
    result = run_sync("sync_chip")
    states = {name: value and value["text"] for name, value in result["states"].items()}
    assert states == {
        "none": None, "unknown": None, "off": "Sync off", "synced": "Synced 2m ago", "just_now": "Synced just now",
        "hours": "Synced 3h ago", "stale": "Synced 2d ago", "pending": "3 pending", "syncing": "Syncing…",
        "loop_syncing": "Syncing…", "offline": "Offline, retry 14:05", "paused": "Paused",
        "attention": "Needs attention", "waiting": "Needs attention", "conflicts": "2 conflicts",
        "one_conflict": "1 conflict"}
    tones = {name: value and value["tone"] for name, value in result["states"].items()}
    assert (tones["synced"], tones["stale"], tones["offline"], tones["pending"]) == ("ok", "warn", "warn", "busy")
    assert result["started_off"] == {"text": "Sync off", "hidden": False, "tone": "off", "label": "Library sync: Sync off"}


def test_the_chip_opens_the_sync_page_in_place_of_the_list_and_a_tab_leaves_it():
    result = run_sync("sync_chip")
    opened = result["opened"]
    assert opened["page_shown"] and opened["main_hidden"] and opened["chip"]["pressed"] == "true"
    assert opened["tabs"] == ["false"] * 7 and opened["title_focused"] == 1
    assert result["closed"] == {"chip": {**opened["chip"], "pressed": "false"}, "page_hidden": True, "main_hidden": False,
                                "tabs": ["true", "false", "false", "false", "false", "false", "false"]}
    assert result["tab"] == {"page_hidden": True, "main_hidden": False,
                             "tabs": ["false", "false", "true", "false", "false", "false", "false"]}


def test_the_status_is_polled_every_30_seconds_only_while_the_tab_is_visible():
    result = run_sync("sync_poll")
    assert result["start"] == {"reads": 1, "timers": 1}
    assert result["after_30s"] == {"reads": 2, "timers": 1}
    assert result["hidden"] == {"reads": 2, "timers": 0} and result["hidden_after_30s"] == {"reads": 2}
    assert result["visible"] == {"reads": 3, "timers": 1}  # read again at once when shown
    assert result["visible_after_30s"] == {"reads": 4, "timers": 1}


@pytest.fixture(scope="module")
def wizard():
    return run_sync("sync_wizard")


def test_the_wizard_signs_in_to_github_with_a_device_code(wizard):
    assert wizard["connect"]["steps"] == ["*1. Connect", "2. Repository", "3. Identity", "4. What syncs", "5. Preview"]
    assert wizard["connect"]["buttons"] == ["Sign in to GitHub", "Use this SSH URL"]
    assert wizard["code"] == {"code": "WDJB-MJHT", "href": "https://github.com/login/device", "rel": "noopener noreferrer",
                              "target": "_blank", "polls_waiting": 1}
    assert wizard["still_waiting"] == {"polls_waiting": 1, "code_shown": 1}  # pending: polls again after the interval
    assert wizard["repository"]["alert"] == "Signed in to GitHub as @octocat."
    assert wizard["repository"]["checked"] == ["library:octocat/agents-library"]  # an existing library is the default


def test_the_wizard_creates_the_repository_and_asks_for_the_identity(wizard):
    assert wizard["identity"]["alert"] == "Created the private repository octocat/my-library."
    assert wizard["identity"]["label"] == "mac-1a2b"  # the suggested label, never the hostname
    assert wizard["identity_refused"]["alert"] == {"text": "Enter a name for commits.", "className": "notice error"}
    setups = [call for call in wizard["calls"] if call[1] == "/ui/api/sync/setup"]
    assert setups == [["POST", "/ui/api/sync/setup", {"name": "Owner", "email": "owner@example.com", "label": "mac-1a2b",
                                                       "github": "octocat/my-library"}]]


def test_the_wizard_checks_access_and_offers_to_add_a_missing_deploy_key(wizard):
    assert wizard["access"]["headings"] == ["Access"]
    assert wizard["access"]["buttons"] == ["Start over", "Add this machine's key on GitHub", "Check access"]
    assert wizard["key_added"]["text"] == "added this machine's deploy key to octocat/my-library"
    assert wizard["scope"]["alert"] == "Access works; the repository is empty."


def test_the_wizard_scope_is_all_on_by_default_and_including_needs_the_upload_list(wizard):
    boxes = {name: (checked, disabled) for name, checked, disabled in wizard["scope"]["boxes"]}
    assert boxes == {"Personal flows": (True, False), "Persona choices": (True, False),
                     "Saved versions (history)": (True, False), "Component switches": (True, False),
                     "github.com/o/r": (True, False), "repos/home-1f2e": (False, True),  # machine-local
                     "Ask before uploading the flows of a repository that is new to the library": (False, False)}
    assert wizard["excluded"]["alert"]["text"] == "history no longer syncs; its files stay on every machine."
    assert wizard["include_asks"]["buttons"][:2] == ["Upload them", "Cancel"]
    assert "2 saved versions to share." in wizard["include_asks"]["text"]
    assert wizard["included"]["alert"]["text"] == "history syncs again."
    scopes = [call[2] for call in wizard["calls"] if call[:2] == ["PUT", "/ui/api/sync/scopes"]]
    assert scopes == [{"exclude": ["history"]}, {"include": ["history"]}, {"include": ["history"], "confirm": "inc1"}]
    assert ["PUT", "/ui/api/sync/settings", {"ask_new_repositories": True}] in wizard["calls"]


def test_the_wizard_preview_lists_the_plan_and_start_sends_its_hash(wizard):
    text = wizard["preview"]["text"]
    for part in ("Upload this library to the empty repository.", "Upload (1)", "user:a  common/a.md (120 B)",
                 "Not uploaded: possible credentials found by the scanner (1)", "common/secret.md (github_token)",
                 "3 saved versions to share.", "Not uploaded: possible credentials in saved versions (1)",
                 "common/old-secret.md (private_key)",
                 "github.com/o/r: 2 files, new to the library"):
        assert part in text, part
    assert wizard["preview"]["buttons"] == ["Back", "Prepare again", "Start sync"]
    assert ["POST", "/ui/api/sync/start", {"confirm": "h123", "confirm_private": False}] in wizard["calls"]
    assert wizard["started"]["headings"] == ["Status", "Machines", "Conflicts", "What syncs", "Access", "Identity",
                                             "Activity", "Disconnect"]
    assert wizard["started"]["alert"]["text"] == "Sync started: sent 1 file, received 0."
    # Every request went to the daemon; the device code never reached the page.
    assert all(path.startswith("/ui/api/sync") for _, path, _ in wizard["calls"])


def test_the_ssh_wizard_confirms_the_host_key_and_the_privacy_it_cannot_check():
    result = run_sync("sync_wizard_ssh")
    assert result["identity"]["steps"][1] == "2. Repository (skipped)"
    assert result["bad_label"]["text"].startswith("The machine label must be")
    assert result["host_keys"]["radios"] == ["SHA256:aaaa", "SHA256:bbbb"]
    assert result["no_choice"]["text"] == "Choose the fingerprint that matches the host's."
    assert result["key"]["key"].startswith("ssh-ed25519 ") and "Copy" in result["key"]["buttons"]
    assert "Start sync (disabled)" in result["unsure"]["buttons"]  # until the owner confirms privacy
    assert "Only I can read this repository." in result["unsure"]["text"]
    assert "Start sync" in result["confirmed"]
    assert result["calls"][1][2]["trust_host_key"] == "SHA256:bbbb"
    assert ["POST", "/ui/api/sync/start", {"confirm": "h9", "confirm_private": True}] in result["calls"]
    # A plan that changed meanwhile is not started; the preview is prepared again.
    assert result["changed"]["alert"]["text"].startswith("the preview changed")
    assert result["calls"][-1] == ["GET", "/ui/api/sync/preview", None]


@pytest.fixture(scope="module")
def connection_choice():
    return run_sync("sync_connection_choice")


def test_existing_library_connection_has_no_default_and_lists_every_path(connection_choice):
    result = connection_choice
    assert result["unselected"]["checked"] == 0 and result["no_start"] == 0
    assert "Start sync (disabled)" in result["unselected"]["buttons"]
    for text in ("common/item-120.md", "retained: excluded", "120 local only", "2 overlaps", "3 local, 4 remote"):
        assert text in result["unselected"]["text"]
    assert "and 21 more" not in result["unselected"]["text"]


def test_connection_details_show_exact_text_and_a_mode_change_discards_old_details(connection_choice):
    result = connection_choice
    assert "Merge and connect" in result["merge"]["buttons"]
    assert "# Local <script>literal</script>" in result["detail"]
    assert "# Exact merged result" in result["detail"]
    assert "private Git history" in result["replace"]["text"]
    assert "# Exact merged result" not in result["replace"]["text"]
    requests = [path for method, path, _ in result["calls"] if method == "GET"]
    assert "/ui/api/sync/preview?connection_mode=merge" in requests
    assert "/ui/api/sync/preview?connection_mode=replace" in requests
    assert "/ui/api/sync/comparison?path=common%2Fitem-0.md&confirm=merge1&connection_mode=merge" in requests


def test_cancel_preserves_contents_and_replacement_confirms_the_current_mode_bound_hash(connection_choice):
    result = connection_choice
    assert result["cancelled"]["starts"] == 0
    assert result["cancelled"]["alert"] == "Connection cancelled; library contents were not changed."
    assert result["changed"]["alert"].startswith("the preview changed")
    starts = [body for method, path, body in result["calls"] if method == "POST" and path.endswith("/start")]
    assert starts == [{"confirm": "replace2", "confirm_private": False, "connection_mode": "replace"},
                      {"confirm": "replace3", "confirm_private": False, "connection_mode": "replace"}]


@pytest.mark.parametrize("scenario", ["sync_connection_recovery", "sync_comparison_recovery"])
def test_an_interrupted_replacement_can_finish_without_another_connection_decision(scenario):
    result = run_sync(scenario)
    assert result["pending"]["buttons"] == ["Finish replacement"]
    assert result["pending"]["inputs"] == 0  # no new connection choice or privacy confirmation
    assert "The replacement was already confirmed." in result["pending"]["text"]
    assert result["failed"]["buttons"] == ["Finish replacement"]  # the accepted plan can be retried
    assert result["failed"]["alert"] == "could not finish the replacement"
    assert result["waiting"] == {"runs": 1, "ariaDisabled": "true"}  # repeated clicks do not run it twice
    assert result["refreshing"] == result["waiting"]  # stays guarded until fresh status replaces the wizard
    runs = [body for method, path, body in result["calls"] if method == "POST" and path.endswith("/run")]
    assert runs == [{}, {}]  # no decision hash, mode or new confirmation
    assert not any(path.endswith("/start") for _, path, _ in result["calls"])
    assert result["recovery_calls"][:2] == [["POST", "/ui/api/sync/run", {}],
                                           ["GET", "/ui/api/sync?fresh=1", None]]
    assert not any(path.split("?")[0].endswith(("/preview", "/comparison"))
                   for _, path, _ in result["recovery_calls"])
    assert result["finished"]["fresh_reads"] == 1
    assert result["finished"]["steps"] is None and result["finished"]["headings"][0] == "Status"
    assert result["finished"]["alert"] == "Replacement finished: sent 0 files, received 1."


def test_finish_replacement_is_not_offered_for_an_unrelated_preview_error():
    result = run_sync("sync_preview_error")
    assert "finish the accepted replacement" in result["pending"]["text"]  # wording alone never authorizes recovery
    assert result["pending"]["buttons"] == ["Back", "Try again"]
    assert not any(path.endswith("/run") for _, path, _ in result["calls"])


@pytest.fixture(scope="module")
def dashboard():
    return run_sync("sync_dashboard")


def test_the_sync_page_shows_every_section_once_sync_runs(dashboard):
    page = dashboard["dashboard"]
    assert page["headings"] == ["Status", "Machines", "Conflicts", "What syncs", "Access", "Identity", "Activity",
                                "Disconnect"]
    for part in ("Repositoryoctocat/agents-library", "Branchmain", "Next fetchin 4 min", "(2m ago)", "Sync now", "Pause"):
        assert part in page["status"], part
    assert "mac-1a2b (this machine)" in page["machines"] and page["machine_buttons"] == 1  # no Remove for this one
    assert "Received from laptop: user:tool" in page["activity"]
    assert "Non-Markdown files changed (scripts): common/tool.py" in page["activity"]
    assert "Changed on two machines and merged line by line: user:doc." in page["activity"]
    assert "user:doc: changed differently on two machines and could not be merged: both changed the same " \
           "lines (2 places)." in page["conflicts"]
    assert "user:doc (persona): changed differently on two machines and not merged: only text files such as " \
           "flows and scripts merge line by line." in page["conflicts"]
    assert "github.com/o/r" in page["scopes"] and "Exclude" in page["scopes"] and "Approve" in page["scopes"]
    assert "GitHub: @octocat" in page["access"] and "Regenerate key" in page["access"]
    assert dashboard["chip"]["text"] == "2 conflicts"


def test_the_sync_page_sends_each_action_to_the_daemon(dashboard):
    keep, mine = "20261005T120000000000Z-aaaaaaaaaa", "20261005T120100000000Z-bbbbbbbbbb"
    assert dashboard["actions"] == [
        ["POST", "/ui/api/sync/machines/remove", {"id": 2}],
        ["POST", "/ui/api/sync/conflicts/resolve", {"id": keep, "action": "keep"}],
        ["POST", "/ui/api/sync/conflicts/resolve", {"id": mine, "action": "mine"}],
        ["POST", "/ui/api/sync/conflicts/resolve", {"id": keep, "action": "dismiss"}],
        ["GET", f"/ui/api/sync/conflict?id={mine}", None],
        ["PUT", "/ui/api/sync/scopes", {"exclude": ["repos/abc"]}],
        ["PUT", "/ui/api/sync/scopes", {"approve": ["repos/def"]}],
        ["PUT", "/ui/api/sync/scopes", {"approve": ["repos/def"], "confirm": "ap1"}],
        ["PUT", "/ui/api/sync/settings", {"paused": True}],
        ["POST", "/ui/api/sync/run", {}],
        ["PUT", "/ui/api/sync/settings", {"name": "Owner Two", "email": "owner@example.com", "label": "mac-1a2b"}],
        ["POST", "/ui/api/sync/check", {}],
        ["POST", "/ui/api/sync/key/regenerate", {}],
        ["POST", "/ui/api/sync/github/forget", {}],
    ]
    assert "Approving repos/def uploads 1 file:" in dashboard["approve_asks"]
    assert dashboard["sync_now"]["text"] == "Synced: sent 1 file, received 0."
    assert dashboard["revoke"] == ["https://github.com/settings/applications"]


def test_a_conflict_opens_side_by_side_with_the_current_text(dashboard):
    # Not a flow's text: both versions read-only on the Sync page.
    assert dashboard["compare"] == [["Current", '{"persona": "a"}', True], ["Yours, kept by sync", '{"persona": "b"}', True]]
    # A flow's text: the editor, current text on the left, the kept version in the split pane.
    opened = dashboard["open_flow"]
    assert opened["page_hidden"] and opened["title"] == "doc" and opened["view_source"]
    assert not opened["side_hidden"] and opened["side"] == "# Mine, kept\n"
    assert opened["side_label"].startswith("Your version, kept by sync on 2026-10-05 12:00")
    assert opened["content"].startswith("---\npersona: tester")


def test_disconnect_says_what_happened_to_the_deploy_key_and_returns_to_the_wizard(dashboard):
    assert dashboard["disconnected"]["alert"]["text"] == (
        "Sync is off on this machine. Removed this machine's deploy key (Agents-Core mac-1a2b) from octocat/agents-library.")
    assert dashboard["disconnected"]["steps"][0] == "*1. Connect" and dashboard["disconnected"]["chip"]["text"] == "Sync off"


def test_a_flow_that_a_sync_updated_while_open_says_so_and_keeps_unsaved_text():
    result = run_sync("sync_notice")
    assert result["other_flow"]["hidden"] and result["same_revision"]["hidden"]  # the revision decides
    assert result["updated"] == {"hidden": False, "text": "Updated from laptop, desk at 14:02.",
                                 "content": "# My unsaved text\n"}
    conflict = result["save_conflict"]
    assert conflict["notice"] == ("Sync updated this flow from laptop, desk at 14:02 while you edited it. "
                                  "Your text is kept on the left.")
    assert conflict["content"] == "# My unsaved text\n" and conflict["side"] == "# Doc from laptop\n"
    assert conflict["side_label"].startswith("Updated from laptop, desk by sync")
    assert conflict["sync_notice"]["hidden"]
    assert result["again"] == {"hidden": False, "text": "Updated from laptop at 14:03."}
    assert result["reloaded"]["hidden"] and result["reloaded"]["content"] == "# Doc again\n"


def test_the_sync_page_keeps_the_header_budget_and_the_csp():
    html, script, style = page_parts()
    header = html[html.index("<header>"):html.index("</header>")]
    # The chip sits beside the version, before the item's controls; it is a button with words.
    assert header.index('id="version"') < header.index('id="sync-chip"') < header.index('id="item-actions"')
    assert re.search(r'<button id="sync-chip"[^>]*aria-controls="sync-page"', header)
    css = css_rules(style)[""]
    # Under the version, in the 32 px its line had: no width taken from the item's controls, so a
    # built-in flow's controls keep the first row at 1250 px (measured in Chromium, not committed).
    assert {"flex-direction": "column", "height": "32px", "margin-right": "auto"}.items() <= css["#brand"].items()
    assert css["header h1"]["line-height"] == "18px" and css["#sync-chip"]["line-height"] == "12px"
    assert css["#sync-chip"]["white-space"] == "nowrap"
    assert css["#sync-page"]["overflow-y"] == "auto"  # it scrolls by itself, like the list
    # The browser never calls GitHub: every request goes through api() to the page's own origin.
    assert "fetch(" not in script.replace('fetch("/ui/api/session"', "").replace("await fetch(path, init)", "")
    assert "github.com" not in script.lower()
    # The placement counts the chip: a tab never covers it.
    assert re.search(r"versionEnd: \$\(\"brand\"\)", script)
    assert run("place") == {"on_pane": "tab", "past_corner": "inline", "after_version": "inline",
                            "too_wide": "row", "narrow": "stack"}


# --- the review round of #170: focus, busy controls, fresh reads, names and robustness -----------

def test_a_rebuilt_part_gives_the_focus_back_to_the_same_control():
    result = run_sync("sync_focus")
    assert result["same_name"] == [0, 1, 0]  # "Remove linux-9f9f", not the first "Remove"
    assert result["same_field"] == [0, 1, 0]  # a switch found by its label
    assert result["fallback"] == [0, 1]  # Pause became Resume: the part's heading
    assert result["outside"] == [0, 1]  # focus elsewhere is left alone (the heading count stays 1)


@pytest.fixture(scope="module")
def more():
    return run_sync("sync_more")


def test_a_busy_page_keeps_the_focus_and_pause_still_answers(more):
    assert more["busy"] == {"sync_now": ["true", False], "pause": [None, False]}  # aria-disabled, never disabled
    assert more["paused_while_busy"] == [["PUT", "/ui/api/sync/settings", {"paused": True}]]
    assert more["after"] == {"sync_now": [None]}


def test_polls_take_the_scanned_status_and_the_page_reads_fresh_when_it_opens(more):
    assert more["fresh_on_open"] == 1 and more["fresh_on_poll"] == 0


def test_a_failed_poll_says_the_status_is_unavailable(more):
    assert more["unavailable"]["text"] == "Sync status unavailable" and more["unavailable"]["tone"] == "warn"
    assert more["available_again"]["text"] == "2 conflicts"


def test_list_buttons_have_names_of_their_own_and_foreign_keys_stay(more):
    names = more["names"]
    assert len(names) == len(set(names))  # two records of one file differ in their time
    assert {"Remove linux-9f9f", "Open the conflict on user:doc, recorded 2026-10-05 12:00:00",
            "Open the conflict on user:doc, recorded 2026-10-05 12:00:07",
            "Use my version of user:doc (persona), recorded 2026-10-05 12:01:00",
            "Approve repos/def", "Copy the public key"} <= set(names)
    assert more["remove_buttons"] == ["Remove linux-9f9f"]  # neither this machine nor a key sync did not add
    assert "Other deploy keys" in more["machines"] and "CI deploy, read-only" in more["machines"]


def test_an_interval_set_elsewhere_shows_in_the_list(more):
    assert more["interval"] == {"options": ["1", "2", "3", "5", "10", "15", "30", "60"], "value": "3"}


def test_bytes_that_are_not_text_say_so(more):
    assert more["binary"] == ["(not text: binary content)", "(not text: binary content)"]


def test_regenerate_key_asks_what_github_will_do_and_refuses_while_signed_out(more):
    assert more["regenerate_question"] == ("Create a new key for this machine? Agents-Core adds it to "
                                           "octocat/agents-library on GitHub, then removes the old one.")
    assert more["signed_out"]["posts"] == 0
    assert more["signed_out"]["alert"]["text"].startswith("Sign in to GitHub first")
    assert more["tab_focused"] == 1  # leaving the page moves the focus to the tab that shows


def test_a_reload_at_the_host_key_step_shows_the_fingerprints_again():
    result = run_sync("sync_hostkey")
    assert result["fingerprints"]["radios"] == ["SHA256:aaaa", "SHA256:bbbb"]
    assert result["fingerprints"]["buttons"] == ["Trust this key"]
    assert result["calls"] == [["POST", "/ui/api/sync/setup", {"again": True}],
                               ["POST", "/ui/api/sync/setup", {"again": True, "trust_host_key": "SHA256:bbbb"}]]
    assert result["trusted"]["key"].startswith("ssh-ed25519 ") and "Check access" in result["trusted"]["buttons"]


@pytest.fixture(scope="module")
def round2():
    return run_sync("sync_round2")


def test_the_wizard_starts_from_the_settings_not_from_a_status_a_scan_old(round2):
    assert round2["wizard_from"] == {"stale_synced": ["connect", None], "stale_off": ["access", "ssh"],
                                     "github": ["access", "github"]}


def test_a_poll_never_replaces_a_fresh_read_that_is_still_pending(round2):
    assert round2["before"] == "2 conflicts" and round2["poll_timers"] == 1
    assert round2["while_fresh"] == {"reads": 1, "chip": "2 conflicts"}  # the fresh read only; no poll was sent
    assert round2["after_fresh"] == {"chip": "Synced 2m ago", "timers": 1}  # its answer, then the next poll


def test_this_machine_is_marked_under_a_title_sync_did_not_give_it(round2):
    machines = round2["machines"]
    assert "laptop key (this machine)" in machines and "GitHub lists no machine" not in machines
    assert "This machine's key is on GitHub as laptop key, a title Agents-Core did not give it" in machines
    assert round2["remove_buttons"] == 0


def test_text_fields_take_no_typing_while_a_request_runs(round2):
    assert round2["busy_field"] == {"read_only": True, "aria": "true"}
    assert round2["idle_field"] == {"read_only": False, "aria": None}


def test_a_choice_made_while_a_request_runs_goes_back():
    result = run_sync("sync_busy_radio")
    assert result["while_busy"] == [["SHA256:aaaa", True], ["SHA256:bbbb", False]]
    assert result["sent"][-1] == {"again": True, "trust_host_key": "SHA256:aaaa"}


def test_a_github_setup_that_stopped_before_its_host_keys_is_set_up_again():
    result = run_sync("sync_hostkey_github")
    assert result["stopped"]["buttons"] == ["Set up again"]  # nothing to confirm on GitHub
    assert "stopped before GitHub's host keys were stored" in result["stopped"]["text"]
    assert result["calls"] == [["POST", "/ui/api/sync/setup", {"again": True}]]
    assert "added this machine's deploy key to octocat/agents-library" in result["again"]["text"]
    assert result["again"]["buttons"] == ["Start over", "Check access"]


def test_a_flow_that_sync_deleted_while_open_says_so():
    result = run_sync("sync_notice")
    assert result["deleted"] == {"hidden": False, "reload_hidden": True,
                                 "text": "Deleted on desk at 14:04 by sync. Your text is still here; copy it to keep it."}
    assert result["deleted_save"] == {"content": "# Kept text\n", "notice": (
        "Sync deleted this flow on desk at 14:04 while you edited it. Your text is kept here; copy it to keep it.")}


# --- the landing page (#188) ------------------------------------------------------------------

@pytest.fixture(scope="module")
def landing():
    return run("landing")


def test_ui_opens_the_landing_page_in_place_of_the_list_and_the_item(landing):
    assert landing["start"] == {"landing": True, "main": False, "active_tabs": [], "item_actions": False,
                                "new_flow": False, "reads": ["/ui/api/overview", "/ui/api/stats"]}


def test_each_block_renders_from_the_api(landing):
    cards = landing["cards"]
    assert "routes each request" in cards["about"]
    assert landing["links"] == [
        ["GitHub", "https://github.com/IEZhu/Agents", "noopener noreferrer"],
        ["README", "https://github.com/IEZhu/Agents#readme", "noopener noreferrer"],
        ["Documentation", "https://github.com/IEZhu/Agents/blob/HEAD/docs/README.md", "noopener noreferrer"],
        ["Issues", "https://github.com/IEZhu/Agents/issues", "noopener noreferrer"]]
    assert cards["stats"].startswith("16 answers in 30 days") and "Today 4 · last 7 days 10" in cards["stats"]
    assert "software_engineer · 9" in cards["stats"] and "Agents · 12" in cards["stats"]
    assert "running for 3h 12m." in cards["stats"] and "Not counted: gone (missing)." in cards["stats"]
    # One bar per day, its level a share of the busiest day.
    assert len(landing["chart"]) == 30 and landing["chart"][10] == "8" and landing["chart"][29] == "4"
    assert landing["chart"].count("0") == 23
    assert landing["app_states"] == ["connected", "none", "configured", "none"]
    assert "● connected" in cards["apps"] and "○ configured" in cards["apps"] and "– not set up" in cards["apps"]
    assert "claude-code 2.0.14 · last seen 1m ago · 12 requests today" in cards["apps"]
    assert "3 requests today came without an app's name" in cards["apps"]
    # #292: what the service changed in the registrations at its last start, and what it left alone.
    assert "The service last updated the Agents-Core registration of Claude Code. Sessions that were open" in cards["apps"]
    assert ("Codex: its registrations were left as they are. /home/u/repo/.codex/config.toml: its Agents-Core "
            "entry was not written by this installation") in cards["apps"]
    assert "Cursor" not in cards["apps"].split("Codex: its registrations")[1]
    # #367: a Claude Code profile with both the plugin's server and another entry.
    assert ("Warning: Claude Code (/home/u/.claude) has the Agents-Core server of the agents-core@x plugin "
            "and also Agents-Core entries in: user (/home/u/.claude.json).") in cards["apps"]
    assert "45 agents; 6 rules, 70 skills, 57 implants" in cards["how"] and "2 repositories in 30 days" in cards["how"]
    assert "microsoft/harrier-oss-v1-270m · 1.1 GiB" in cards["system"]
    assert "28 built-in, 3 personal, 2 in repositories" in cards["system"]
    assert "/opt/agents2.0 GiBCopy" in cards["system"] and "/opt/agents/logsmissingCopy" in cards["system"]


def test_answers_run_along_the_diagram_one_step_at_a_time(landing):
    assert landing["steps"] == 6 and landing["lit"] == [0] and landing["step_timers"] == 1
    assert landing["lit_after_a_step"] == [1]
    # The first statistics run their three newest answers, oldest first.
    assert re.fullmatch(r"\d\d:\d\d An app → software_engineer → Agents", landing["event_line"])
    assert landing["events_list"] == []


def test_the_page_polls_the_statistics_and_reads_the_overview_when_it_opens(landing):
    assert landing["reads_after_a_poll"] == ["/ui/api/overview", "/ui/api/stats", "/ui/api/stats"]


@pytest.mark.parametrize("scenario", ["landing", "landing_stored_off"])
def test_every_tab_leaves_the_landing_page_and_the_version_opens_it_again(scenario):
    tabs = run(scenario)["tabs"]
    assert [entry["tab"] for entry in tabs] == ["flows", "agents", "rules", "skills", "implants", "history", "memory"]
    assert all(entry["left"] and entry["back"] for entry in tabs), tabs


def test_the_choice_sends_ui_to_flows_and_survives_a_reload(landing):
    assert landing["stored"] == [["agents-ui-landing-off", "1"]]
    reloaded = run("landing_stored_off")
    assert reloaded["start"] == {"landing": False, "main": True, "active_tabs": ["flows"], "item_actions": False,
                                 "new_flow": True, "reads": []}


# --- the overview's Updates section (#381) -----------------------------------------------------

def test_the_updates_section_shows_the_channel_and_saves_a_pick():
    result = run("landing_updates")
    start = result["start"]["text"]
    for shown in ("Agents-Core 26.10.06.1200", "Followsmain (the default)", "Checked outmain",
                  "Scheduled updateson, every 15 min when the service is idle", "up_to_date",
                  "Updates fast-forward main at the next scheduled run"):
        assert shown in start, shown
    # The fixed note leaves when a save applies to `when` (also 'local' and scheduled updates off) and
    # says that an exported branch never switches (#381 review round 2).
    assert "only steers fast-forwards: it never switches branches" in start and "applies it" not in start
    assert result["start"]["radios"] == [["main", True, False], ["dev", False, False]]
    assert result["start"]["save"] == ["Save", True]  # nothing to save yet
    assert result["kept_after_poll"]  # the statistics' poll does not rebuild the choice
    assert result["picked"]["save"] == ["Save", False]
    assert result["puts"] == [{"expected_revision": "r1", "branch": "dev", "allow_downgrade": False}]
    assert result["confirms"] == []
    saved = result["saved"]
    assert "Followsdev (set in .env)" in saved["text"] and "The switch from main to dev happens" in saved["text"]
    assert saved["alert"].startswith("Saved: this installation follows dev. The switch from main to dev happens")
    assert saved["save"] == ["Save", True] and saved["radios"] == [["main", False, False], ["dev", True, False]]


def test_a_downgrade_is_saved_only_after_the_confirmation():
    result = run("landing_updates_down")
    assert [put["allow_downgrade"] for put in result["puts"]] == [False, True]
    assert {put["expected_revision"] for put in result["puts"]} == {"r1"}
    assert len(result["confirms"]) == 1 and "would go back to older code" in result["confirms"][0]
    assert "--allow-downgrade" not in result["confirms"][0] and "Follow main anyway?" in result["confirms"][0]
    assert result["saved"]["alert"].startswith("Saved: this installation follows main.")
    assert "Followsmain (set in .env)" in result["saved"]["text"]


def test_a_declined_downgrade_saves_nothing():
    result = run("landing_updates_down_declined")
    assert result["puts"] == [{"expected_revision": "r1", "branch": "main", "allow_downgrade": False}]
    assert len(result["confirms"]) == 1
    assert result["saved"]["alert"] == "Not saved: this installation still follows dev."
    assert "Followsdev (set in .env)" in result["saved"]["text"] and result["saved"]["save"] == ["Save", False]


def test_a_conflict_shows_the_setting_as_it_is_now():
    result = run("landing_updates_conflict")
    assert len(result["puts"]) == 1 and result["reads"] == ["/ui/api/updates", "/ui/api/updates"]  # the PUT, then a GET
    assert result["saved"]["alert"].startswith("Not saved: the update channel changed")
    assert "Followsdev (set in .env)" in result["saved"]["text"] and result["saved"]["save"] == ["Save", True]


def test_the_landing_page_opens_without_storage():
    result = run("landing_nostorage")
    assert result["start"]["landing"] and result["cards"]["stats"].startswith("16 answers") and result["stored"] == []


def test_with_reduced_motion_the_diagram_stays_still_and_the_answers_are_a_list():
    result = run("landing_reduced")
    assert result["lit"] == [] and result["step_timers"] == 0 and result["lit_after_a_step"] == []
    assert result["event_line"] is None and len(result["events_list"]) == 4
    assert result["events_list"][0].endswith("Claude Code → ux_designer (switch) → Agents")


def test_empty_statistics_and_an_app_that_is_configured_but_not_connected():
    result = run("landing_empty")
    assert result["cards"]["stats"].startswith("0 answers in 30 days")
    assert "No answers in the last 30 days." in result["cards"]["stats"] and set(result["chart"]) == {"0"}
    assert result["app_states"] == ["configured", "none", "configured", "none"]
    assert result["event_line"] == "No answers yet." and result["step_timers"] == 0


def test_the_landing_page_keeps_still_under_reduced_motion_and_stacks_on_narrow_screens():
    html, _, style = page_parts()
    assert 'id="version-link" href="#overview"' in html
    assert re.search(r"\.card \{[^}]*border-radius: var\(--r-card\)", style)
    assert re.search(r"@media \(prefers-reduced-motion: reduce\) \{ \.diagram \.step \{ transition: none; \} \}", style)
    assert re.search(r"@media \(max-width: 760px\) \{ #landing-grid, \.tops \{ grid-template-columns: minmax\(0, 1fr\); \} \}", style)


# --- History (#189) -------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def history():
    return run("history")


def test_the_history_tab_lists_repositories_most_recent_first_with_their_age(history):
    assert history["list"] == {"list": ["History (3)", "agents", "project-a", "gone"], "count": "", "query": ""}
    assert history["chips"] == [["2m"], ["3h"], ["unavailable"]]


def test_a_history_opens_like_a_flow_newest_first_with_its_files(history):
    assert history["pane"] == {"hist": True, "welcome": False, "h_actions": True, "group_pane": "hist", "title": "agents",
                               "meta": "/code/agents · 45 entries · 585.9 KiB", "seg": ["true", "false"]}
    assert history["files"] == [["history.md · 45", "current"], ["history/2026-09.md · 2", "2026-09"]]
    assert history["rendered"] == 20 and history["more"] == "Show earlier entries (25 more)"
    (heading, meta, body), second = history["first"]
    assert re.fullmatch(r"\d\d\.\d\d 12:00 · ux_designer · keep", heading) and second[0].endswith(" · lawyer · keep")
    assert meta.endswith(" · 000000000001") and "Outcome: answer 1" in body and "Tags: #t" in body


def test_contents_list_every_entry_grouped_by_day(history):
    assert history["toc_entries"] == 45
    toc = history["toc"]
    assert toc[:4] == ["md-toc-item md-l1 h-day:Today", "md-toc-item md-l2:12:00 ux_designer",
                       "md-toc-item md-l2:11:00 lawyer", "md-toc-item md-l1 h-day:Yesterday"]
    assert re.fullmatch(r"md-toc-item md-l1 h-day:\d\d\.\d\d\.\d{4}", toc[5])


def test_earlier_entries_load_in_portions_as_the_reader_scrolls_or_picks_them(history):
    assert history["after_scroll"] == {"rendered": 40, "more": "Show earlier entries (5 more)"}
    assert history["after_contents"] == {"rendered": 45, "scrolled": 1, "more_hidden": True}
    assert history["reads"][:3] == ["/ui/api/history?workspace=w-1&limit=20",
                                    "/ui/api/history?workspace=w-1&file=current&before=25&limit=20",
                                    "/ui/api/history?workspace=w-1&file=current&before=5&limit=5"]


def test_source_shows_the_file_and_the_select_opens_an_archive(history):
    assert history["source"] == {"value": "---\nrepo: x\n---\nraw current", "label": "history.md (read-only)",
                                 "shown": True, "rendered_hidden": True}
    assert history["archive"]["rendered"] == 2 and history["archive"]["toc_entries"] == 2
    assert history["reads"][3] == "/ui/api/history?workspace=w-1&limit=20&file=2026-09"


def test_the_search_matches_names_here_and_entry_text_on_the_server(history):
    assert history["search_name"] == {"list": ["History (3)", "project-a"], "count": "1 of 3", "query": "proj"}
    assert history["search_pending"]["list"] == ["History (3)", "Searching…"]
    assert history["search_text"] == {"list": ["History (3)", "project-a [in text]"], "count": "1 of 3", "query": "needle"}


def test_a_repository_whose_directory_is_gone_says_so(history):
    assert history["gone"] == {"title": "gone", "notice": "This repository's directory is gone, so its history cannot be read.",
                               "notice_hidden": False, "seg_hidden": True, "file_hidden": True, "rendered_hidden": True}


def test_a_link_opens_the_repository_at_its_entry(history):
    assert history["link"] == {"rendered": 31, "scrolled": 1, "title": "agents"}
    assert history["reads"][-1] == "/ui/api/history?workspace=w-1&limit=20&entry=00000000001f"


def test_a_fallback_entry_moves_into_the_project_of_its_named_folder():
    """#292: "Without a project" offers the project that holds the folder the session named."""
    result = run("history_adopt")
    assert result["list"]["list"][:3] == ["History (4)", "Without a project", "agents"]
    assert "Named directory: /code/project-a/sub" in result["entry"] and "Move to a project" in result["entry"]
    question, suggested = result["prompt"]
    assert "1. agents (/code/agents)" in question and "2. project-a (/code/project-a)" in question
    assert suggested == "2"
    assert result["posted"] == [{"to": "w-2", "entries": ["0000000000c8"]}]
    assert result["title"] == "project-a"  # the journal is empty now: the project opens


def test_delete_entry_asks_naming_the_entry_then_shows_the_file_again(history):
    delete = history["delete"]
    assert re.fullmatch(r"Delete the entry \d\d\.\d\d 12:00 · ux_designer · keep \(000000000001\) from history\.md\? "
                        r"It cannot be undone from this page\.", delete["confirm"])
    assert [(post["workspace"], post["file"], post["entry"]) for post in delete["posted"]] == [("w-1", "current", "000000000001")]
    assert delete["posted"][0]["time"].endswith("Z")
    assert delete["repos_read_again"] == 1 and delete["reread"] == "/ui/api/history?workspace=w-1&limit=20&file=current"
    assert delete["rendered"] == 20 and delete["first"].endswith(" · lawyer · keep") and "44 entries" in delete["meta"]


def test_the_landing_pages_answers_link_to_their_entries(landing):
    # The diagram's line runs the three newest answers, oldest first, and links the one it shows; a link
    # carries the entry's time too, as ids repeat.
    link = r"#history/w-1/00000000000{}/\d{{4}}-\d\d-\d\dT\d\d%3A\d\d%3A\d\d\.\d+Z"
    [shown] = landing["event_links"]
    assert re.fullmatch(link.format(3), shown)
    reduced = run("landing_reduced")["event_links"]
    assert len(reduced) == 4 and all(re.fullmatch(link.format(n + 1), href) for n, href in enumerate(reduced))


# --- the Autodev page (#348): the autodev schedule's settings, switch and status -----------------

def run_autodev(scenario):
    """An Autodev scenario against a scripted /ui/api/autodev whose settings are the daemon's own
    defaults (`editable(DEFAULTS)`); times print in UTC."""
    from src.daemon.autodev_ui import editable
    from src.schedules.config import DEFAULTS
    completed = subprocess.run([NODE, str(ROOT / "tests" / "flows_ui_page_harness.mjs"), str(PAGE), scenario],
                               capture_output=True, text=True, timeout=60, check=True,
                               env={**os.environ, "TZ": "UTC", "AUTODEV_DEFAULTS": json.dumps(editable(DEFAULTS))})
    return json.loads(completed.stdout)


@pytest.fixture(scope="module")
def autodev():
    return run_autodev("autodev")


DEFAULT_PROFILES = {
    "select": {"client": "claude", "claude": ["opus", "high"], "codex": ["", ""]},
    "implement": {"client": "claude", "claude": ["opus", "xhigh"], "codex": ["", ""]},
    "submit": {"client": "claude", "claude": ["opus", "high"], "codex": ["", ""]},
    "code-review-pass": {"client": "codex", "claude": ["", ""], "codex": ["gpt-6.1-sol", "high"], "followup": "medium"},
    "change-premortem": {"client": "claude", "claude": ["opus", "high"], "codex": ["", ""], "role": "sysadmin"},
}
DEFAULT_FORM = {"times": "02:17, 13:47", "catch_up": "120", "hours": "08:00-23:00,00:00-06:00", "ac": True,
                "limits": ["3", "3", "120"], "profiles": DEFAULT_PROFILES}


def test_the_autodev_chip_opens_the_page_in_place_of_the_list(autodev):
    assert autodev["opened"] == {"shown": True, "main_hidden": True, "chip": "true", "title_focused": 1,
                                 "tabs": ["false"] * 7, "gets": 1}
    assert autodev["left"] == {"shown": False, "main_hidden": False, "chip": "false"}
    assert autodev["tab"] == {"shown": False, "main_hidden": False, "chip": "false",
                              "tabs": ["false", "true", "false", "false", "false", "false", "false"]}


def test_the_autodev_page_renders_the_defaults(autodev):
    assert autodev["form"] == DEFAULT_FORM
    assert autodev["efforts"]["claude"] == ["", "low", "medium", "high", "xhigh", "max"]
    # The later reviews' effort is its own visible setting, offered from the review client's list.
    assert autodev["efforts"]["followup"][:4] == ["", "none", "minimal", "low"] and "ultra" in autodev["efforts"]["followup"]
    assert autodev["status"] == {
        "state": "Off.", "next": "Next slot when on: 2026-10-12 13:47.", "switch": "Turn on",
        "runs": "2026-10-11 13:47 · dry-run · slot · failed: infranetwork: github.com unreachable"
                "2026-10-11 02:17 · dry-run · slot · completed · select"}


def test_the_autodev_page_shows_codex_unavailable_with_the_reason(autodev):
    codex = autodev["codex"]
    assert codex["select"] == ("Codex is unavailable as this stage's client: the stage probes have not passed yet: run "
                               "`python -m src.schedules codex-probe --kind stage --confirm-live-probe`.")
    assert codex["implement"].startswith("Codex is unavailable as this stage's client: this stage commits")
    assert codex["clients"] == codex["implement_clients"] == ["Claude", "Codex (unavailable)"]
    assert codex["review"].startswith("Before every step the runner checks Codex with model-free probes")
    available = run_autodev("autodev_codex")["codex"]
    assert available["select"] == "Codex can run this stage: the stage probes passed (2026-10-11 11:00)."
    assert available["clients"] == ["Claude", "Codex"] and available["implement_clients"][1] == "Codex (unavailable)"


def test_the_autodev_page_offers_run_mode_only_on_a_recent_passing_ready(autodev):
    assert autodev["mode"] == [["dry-run", "dry-run", False], ["run", "run (not ready)", True]]
    assert autodev["automatic"]["missing"] == [
        "the last `python -m src.schedules autodev ready` (2026-10-11T09:05:00+00:00) did not pass", "the API token",
        "sandbox probe implement in scheduled mode: no record; run `python -m src.schedules probe --mode scheduled "
        "--kind implement --confirm-live-probe`"]
    assert autodev["automatic"]["text"].startswith("Last `autodev ready`: did not pass (2026-10-11 09:05).Run mode (real "
                                                   "runs on the schedule) cannot be turned on here; missing:")
    assert "This page reads no credential: run `python -m src.schedules autodev ready` in a terminal" \
        in autodev["automatic"]["text"]
    assert "autodev enable --mode run --accept-shared-account`; turning the schedule off or to dry-run withdraws the " \
        "acceptance." in autodev["automatic"]["text"]
    assert autodev["enabled"]["post"] == ["POST", "/ui/api/autodev/enable", {"mode": "dry-run"}]
    assert autodev["enabled"]["status"]["state"] == "On, mode dry-run." and autodev["enabled"]["status"]["switch"] == "Turn off"
    assert autodev["enabled"]["alert"] == {
        "text": "Turned on in dry-run. Then run `python -m src.schedules autodev install` so that ticks start.",
        "className": "notice ok", "items": []}
    assert autodev["disabled"] == {"post": ["POST", "/ui/api/autodev/disable"],
                                   "status": {**autodev["status"], "state": "Off.", "switch": "Turn on"}}


def test_the_autodev_page_saves_every_setting_with_the_revision_it_read(autodev):
    put = autodev["saved"]["put"]
    assert put["expected_revision"] == ""  # no autodev.json yet: the defaults
    settings = put["settings"]
    assert settings["times"] == ["02:17", "13:47"] and settings["catch_up_minutes"] == 77  # typed before leaving
    assert settings["limits"] == {"max_reviews": 4, "max_bot_rounds": 3, "max_wait_minutes": 120}
    assert settings["stages"]["implement"] == {"client": "claude", "claude": {"model": "opus", "effort": "xhigh"},
                                               "codex": {"model": "gpt-6.1-sol", "effort": "ultra"}}
    assert settings["stages"]["select"]["codex"] is None
    assert settings["delegates"]["code-review-pass"] == {"client": "codex", "claude": None,
                                                         "codex": {"model": "gpt-6.1-sol", "effort": "high"},
                                                         "effort_followup": "low"}
    assert settings["delegates"]["change-premortem"]["role"] == "software_engineer"
    assert "enabled" not in settings and "mode" not in settings  # only the switch changes them
    assert autodev["saved"]["alert"] == {"text": "Saved.", "className": "notice ok", "items": []}
    assert autodev["back"] == {"shown": True, "main_hidden": True, "chip": "true", "catch_up": "77", "gets": 2}


def test_the_autodev_page_shows_a_refusal_and_keeps_what_was_typed(autodev):
    assert autodev["refused"] == {"alert": {"text": "Not saved; autodev.json is unchanged:", "className": "notice error",
                                            "items": ["times: '25:00' is not a time of day HH:MM"]},
                                  "times": "25:00, 13:47", "puts": 2}
    # The switch keeps the typed form and the revision it was read at; the switch alone (enabled and
    # mode, which the revision leaves out) changed nothing else, so the next save is accepted.
    assert autodev["enabled"]["times"] == "25:00, 13:47"
    assert autodev["after_switch"] == {"put": "r4", "alert": "Saved."}
    assert autodev["defaults"] == {"form": DEFAULT_FORM, "alert": "The defaults are in the form; Save writes them."}
    # The defaults are unsaved edits: a read on coming back keeps them in the form.
    assert autodev["defaults_kept"] == DEFAULT_FORM


@pytest.fixture(scope="module")
def autodev_races():
    return run_autodev("autodev_races")


def test_autodev_reload_asks_before_it_drops_unsaved_edits(autodev_races):
    assert autodev_races["reload_no"] == {"confirms": ["Discard the Autodev settings you have not saved?"], "gets": 1,
                                          "catch_up": "55"}
    assert autodev_races["reload_yes"] == {"confirms": 2, "gets": 2, "catch_up": "120"}


def test_autodev_sends_one_request_at_a_time_and_a_saved_form_is_clean(autodev_races):
    assert autodev_races["busy"] == {"puts": 1, "alert": "Saved."}
    # The next read after a save shows a change made elsewhere: nothing unsaved holds the form.
    assert autodev_races["clean"] == {"catch_up": "45", "max_reviews": "5"}


def test_autodev_defaults_in_a_clean_form_survive_a_read(autodev_races):
    kept = autodev_races["defaults_kept"]
    assert (kept["catch_up"], kept["max_reviews"]) == ("120", "3") and kept["gets"] == 4


def test_autodev_drops_a_read_that_a_save_overtook(autodev_races):
    stale = autodev_races["stale"]
    assert stale["catch_up"] == "30"  # the saved form, not the older settings the read carried
    assert stale["put"] == stale["saved_at"] and stale["alert"] == "Saved."


def test_autodev_switch_with_unsaved_edits_keeps_the_revision_read(autodev_races):
    switched = autodev_races["switched"]
    assert switched["state"] == "On, mode dry-run." and switched["times"] == switched["times_after"] == "04:00"
    assert switched["put"] == switched["read_at"]
    assert switched["alert"] == {"text": "autodev.json changed since the page read it; reload to see it",
                                 "className": "notice error", "items": []}


def test_the_autodev_page_turns_run_mode_on_with_the_acceptance_once_ready():
    ready = run_autodev("autodev_ready")
    assert ready["mode"] == [["dry-run", "dry-run", False], ["run", "run (real runs on the schedule)", False]]
    assert ready["automatic"]["missing"] is None
    assert ready["automatic"]["text"].startswith("Last `autodev ready`: passed (2026-10-11 09:05).Run mode (real runs "
                                                 "on the schedule) can be turned on here: `autodev ready` passed within "
                                                 "the last 15 minutes, and your acceptance of the residual risks "
                                                 "(2026-10-11 09:00) is current.")
    # "No" to the acceptance sends nothing; "yes" sends the flag, as the CLI's --accept-shared-account.
    [question] = ready["declined"]["confirms"]
    assert question.startswith("Turn on real runs on the schedule under your GitHub account? You accept these "
                               "residual risks (plan section 11):\n\n1. A model read the keys. Residual risk: a "
                               "sandbox bug.\n2. ")
    assert "\n4. The agent pushed to main. Residual risk: a broker bug." in question
    assert ready["declined"]["posts"] == 0
    assert ready["enabled"]["post"] == ["POST", "/ui/api/autodev/enable", {"mode": "run", "accept_shared_account": True}]
    assert ready["enabled"]["status"]["state"] == "On, mode run." and ready["enabled"]["alert"]["text"].startswith(
        "Turned on in run.")
    # A refusal lists what is missing.
    assert ready["refused"]["post"] == {"mode": "run", "accept_shared_account": True}
    assert ready["refused"]["alert"] == {
        "text": "the automatic mode is not ready: 3 condition(s) missing", "className": "notice error",
        "items": [
                  "the last `python -m src.schedules autodev ready` (2026-10-11T09:05:00+00:00) did not pass", "the API token",
                  "sandbox probe implement in scheduled mode: no record; run `python -m src.schedules probe --mode scheduled "
                  "--kind implement --confirm-live-probe`"]}
    assert ready["refused"]["state"] == "Off."


@pytest.fixture(scope="module")
def autodev_save_edits():
    return run_autodev("autodev_save_edits")


def test_autodev_keeps_edits_made_while_a_save_is_pending(autodev_save_edits):
    result = autodev_save_edits
    assert result["saved"] == {"catch_up": "66", "followup": "low", "unload_blocked": True,
                               "saved_at": result["saved"]["saved_at"],
                               "alert": {"text": "Saved; later edits are not saved.", "className": "notice", "items": []}}
    assert result["pending"] == {"gets": 1, "catch_up": "66", "followup": "low", "submitted": 55, "stored": 55}
    assert result["kept"] == {"catch_up": "66", "followup": "low", "gets": 2, "unload_blocked": True,
                              "confirms": ["Discard the Autodev settings you have not saved?"]}
    saved = result["resaved"]
    assert saved["put"]["expected_revision"] == result["saved"]["saved_at"]
    assert saved["put"]["settings"]["catch_up_minutes"] == 66
    assert saved["put"]["settings"]["delegates"]["code-review-pass"]["effort_followup"] == "low"
    assert saved["alert"] == "Saved." and saved["unload_blocked"] is False


def test_autodev_refused_save_keeps_later_corrections_and_the_revision(autodev_save_edits):
    refused = autodev_save_edits["refused"]
    assert refused == {"times": "04:00", "catch_up": "77", "gets": 2, "unload_blocked": True,
                       "read_at": refused["read_at"], "stored_at": refused["read_at"],
                       "alert": {"text": "Not saved; autodev.json is unchanged:", "className": "notice error",
                                 "items": ["times: '25:00' is not a time of day HH:MM"]}}
    corrected = autodev_save_edits["corrected"]
    assert corrected["put"]["expected_revision"] == refused["read_at"]
    assert corrected["put"]["settings"]["times"] == ["04:00"]
    assert corrected["put"]["settings"]["catch_up_minutes"] == 77
    assert corrected["alert"] == "Saved." and corrected["unload_blocked"] is False


def test_autodev_later_edits_cannot_overwrite_another_writers_different_field():
    result = run_autodev("autodev_save_writer")
    saved = result["saved"]
    assert saved["catch_up"] == "66" and saved["hours"] == DEFAULT_FORM["hours"]
    assert saved["unload_blocked"] is True
    assert saved["alert"]["text"] == "Saved; later edits are not saved."
    refused = result["refused"]
    assert refused["put"]["expected_revision"] == saved["saved_at"] != refused["stored_at"]
    assert refused["put"]["settings"]["catch_up_minutes"] == 66
    assert refused["put"]["settings"]["allowed_hours"] == DEFAULT_FORM["hours"]
    assert refused["catch_up"] == "66" and refused["hours"] == DEFAULT_FORM["hours"]
    assert refused["stored_catch_up"] == 55 and refused["stored_hours"] == "07:00-20:00"
    assert refused["alert"] == {"text": "autodev.json changed since the page read it; reload to see it",
                                "className": "notice error", "items": []}
    assert refused["unload_blocked"] is True


def test_autodev_keeps_stored_values_the_lists_lack_and_shows_a_stored_run_mode():
    stored = run_autodev("autodev_stored")
    assert stored["stored"]["select_effort"] == "ultra"
    assert stored["stored"]["select_options"][-1] == ["ultra", "ultra (Claude does not take it)", False]
    assert stored["stored"]["followup"] == "minimal"
    assert "On, mode run.Every tick checks `autodev ready` before a scheduled run and refuses it while a condition " \
        "is missing; the latest runs say why." in stored["stored"]["status"]
    assert stored["status"]["switch"] == "Turn off"
    # The later reviews' list follows the review's client and keeps the stored value, marked.
    assert stored["client_changed"] == {"followup": "minimal", "options": [
        ["", "Same as the first", False], ["low", "low", False], ["medium", "medium", False], ["high", "high", False],
        ["xhigh", "xhigh", False], ["max", "max", False], ["minimal", "minimal (Claude does not take it)", False]]}
    assert stored["saved"] == {"select": {"model": "opus", "effort": "ultra"},
                               "review": {"client": "claude", "claude": None,
                                          "codex": {"model": "gpt-6.1-sol", "effort": "high"},
                                          "effort_followup": "minimal"},
                               "alert": "Saved."}


def test_autodev_shows_an_invalid_file_without_a_form_or_switch():
    assert run_autodev("autodev_invalid")["invalid"] == {
        "shown": True, "main_hidden": True, "chip": "true", "problems": ["times must be a non-empty list of HH:MM"],
        "state": "Unknown: autodev.json is invalid.", "controls": []}


def test_the_autodev_link_opens_the_page_and_clears_the_hash():
    assert run_autodev("autodev_link")["opened"] == {"shown": True, "main_hidden": True, "chip": "true", "gets": 1,
                                                     "replaced": [[None, "", "/ui"]], "title_focused": 1}


def test_the_autodev_page_keeps_the_header_budget():
    html, script, style = page_parts()
    header = html[html.index("<header>"):html.index("</header>")]
    assert header.index('id="sync-chip"') < header.index('id="autodev-chip"') < header.index('id="item-actions"')
    assert re.search(r'<button id="autodev-chip"[^>]*aria-controls="autodev-page"', header)
    css = css_rules(style)[""]
    assert css["#autodev-chip"]["line-height"] == "12px" and css["#autodev-chip"]["white-space"] == "nowrap"
    assert css["#chips"]["display"] == "flex" and css["#autodev-page"]["overflow-y"] == "auto"
    # Every request goes through api() to the page's own origin.
    assert '"/ui/api/autodev"' in script and "/ui/api/autodev/enable" in script


# --- Memory (#297) --------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def memory():
    return run("memory")


def test_the_memory_tab_lists_projects_with_their_directories_and_notes(memory):
    assert memory["list"] == {"list": ["Memory (2)", "agents", "Outside projects", "Codex: no memory files.",
                                       "Cursor keeps no memory in files."], "count": "", "query": ""}
    assert memory["chips"] == [["2m", ".claude 3", ".claude-work 1"], ["1d", ".claude 1"]]


def test_a_project_opens_its_newest_directory_with_the_others_in_the_select(memory):
    pane = memory["pane"]
    assert pane == {**pane, "mem": True, "welcome": False, "actions": True, "group_pane": "mem", "title": "agents",
                    "store": "/home/me/.claude", "seg": ["true", "false"]}
    assert pane["meta"] == "/home/me/code/agents · /home/me/.claude/projects/-home-me-code-agents/memory · 3 items"
    assert pane["stores"] == [["~/.claude · 3", "/home/me/.claude"], ["~/.claude-work · 1", "/home/me/.claude-work"]]
    assert pane["notice"] == {"text": "MEMORY.md links to missing files: gone.md", "kind": "notice", "buttons": []}


def test_items_follow_the_index_and_contents_name_its_problems(memory):
    assert memory["sections"] == ["workflow", "zsh", "loose.md", "MEMORY.md"]
    assert memory["toc"] == ["md-toc-item md-l1 m-group:In MEMORY.md", "md-toc-item md-l2:workflow", "md-toc-item md-l2:zsh",
                             "md-toc-item md-l1 m-group:Not in MEMORY.md", "md-toc-item md-l2:loose.md",
                             "md-toc-item md-l1 m-group:Broken links", "md-toc-item md-l2:Gone → gone.md",
                             "md-toc-item md-l1:MEMORY.md"]
    workflow = memory["workflow"]
    assert workflow["chips"] == ["feedback"]  # the type badge
    assert re.fullmatch(r"feedbackworkflow\.md · modified \d{4}-\d\d-\d\d \d\d:\d\d · 120 B", workflow["meta"])
    assert workflow["description"] == "restate first"
    assert workflow["buttons"] == ["Edit", "Copy to ~/.claude-work", "Move to ~/.claude-work", "Delete"]
    assert memory["loose_buttons"] == ["Edit", "Add to MEMORY.md", "Copy to ~/.claude-work", "Move to ~/.claude-work",
                                       "Delete"]
    assert memory["index_buttons"] == ["Edit"]


def test_a_known_name_in_double_brackets_links_its_item(memory):
    assert memory["named_link"] == {"anchors": [["#memory:Issue%20%28x%29%20*workflow*", "Issue (x) *workflow*"]],
                                    "text": "See Issue (x) *workflow* and [[nobody]]."}
    assert memory["workflow"]["links"] == ["#memory:zsh"]
    assert "See zsh and [[nobody]]." in memory["workflow"]["text"]
    assert memory["link_scrolled"] == 1


def test_source_shows_each_file_as_it_is(memory):
    assert memory["source"] == ["---\nname: zsh\ndescription: \"arrays start at 1\"\nmetadata:\n  type: reference\n---\n\n"
                                "Body of zsh.\n"]


def test_a_save_sends_the_version_shown_and_a_conflict_keeps_the_text_and_offers_a_reload(memory):
    assert memory["editor"]["buttons"] == ["Save", "Cancel"] and memory["editor"]["value"].startswith("---\nname: zsh")
    conflict = memory["conflict"]
    assert conflict["editing"] and conflict["notice"]["kind"] == "notice error" and conflict["notice"]["buttons"] == ["Reload"]
    assert conflict["notice"]["text"].startswith("file_changed: zsh.md changed since it was shown. Your text stays in the editor")
    method, path, body = conflict["put"]
    assert (method, path) == ("PUT", "/ui/api/memory/file") and body["sha256"].startswith("zshmd") and body["file"] == "zsh.md"
    saved = memory["saved"]
    assert not saved["editing"] and saved["notice"] == {"text": "Saved zsh.md.", "kind": "notice ok", "buttons": []}
    assert saved["put"][2]["text"] == "new zsh text\n" and "new zsh text" in saved["text"]
    assert not memory["reloaded"]["editing"] and "new zsh text" in memory["reloaded"]["text"]


def test_copy_shows_both_versions_when_the_target_has_the_file_and_replace_names_it(memory):
    compare = memory["compare"]
    assert compare["pres"] == ["new zsh text\n", "Older zsh.\n"]
    assert compare["buttons"] == ["Replace in ~/.claude-work", "Cancel"]
    assert compare["call"][2] == {"store": "/home/me/.claude", "project": "-home-me-code-agents", "file": "zsh.md",
                                  "sha256": compare["call"][2]["sha256"], "to_store": "/home/me/.claude-work", "move": False}
    replaced = memory["replaced"]
    assert replaced["call"][2]["replace_sha256"] == "t" * 64
    assert replaced["notice"]["text"] == "Copied zsh.md to ~/.claude-work, with its MEMORY.md line."
    assert replaced["buttons"][0] == "Edit"  # the comparison is gone


def test_move_and_delete_ask_first_and_say_where_the_file_went(memory):
    moved = memory["moved"]
    assert moved["confirm"] == ("Move zsh.md from ~/.claude to ~/.claude-work? It leaves ~/.claude, and a copy goes to "
                                "the service's memory trash.")
    assert moved["call"][2]["move"] is True and moved["sections"] == ["workflow", "loose.md", "MEMORY.md"]
    assert moved["notice"]["text"] == ("Moved zsh.md to ~/.claude-work, with its MEMORY.md line. Its line stays in this "
                                       "directory's MEMORY.md (file_changed: MEMORY.md changed since it was shown).")
    deleted = memory["deleted"]
    assert deleted["confirm"] == ("Delete loose.md from ~/.claude? The file moves to the service's memory trash, and its "
                                  "MEMORY.md line is removed.")
    assert deleted["call"][1:] == ["/ui/api/memory/delete", {"store": "/home/me/.claude", "project": "-home-me-code-agents",
                                                            "file": "loose.md", "sha256": deleted["call"][2]["sha256"]}]
    assert deleted["notice"]["text"] == ("Deleted loose.md. A copy is kept in "
                                         "/state/memory-trash/x/claude/-home-me-code-agents/loose.md.")


def test_an_item_outside_the_index_joins_it_with_its_name_and_description(memory):
    method, path, body = memory["indexed"]["call"]
    assert (method, path, body["file"], body["sha256"]) == ("PUT", "/ui/api/memory/file", "MEMORY.md", "i" * 64)
    assert body["text"].endswith("- [Gone](gone.md) — deleted\n- [loose](loose.md)\n")
    assert memory["indexed"]["notice"]["text"] == "Added loose.md to MEMORY.md."
    assert "Add to MEMORY.md" not in memory["indexed"]["buttons"]


def test_a_new_item_asks_for_a_file_name_and_a_type_and_joins_the_index(memory):
    assert memory["draft"] == {"first": "New item", "file": "new-item.md", "type": "feedback",
                               "types": ["user", "feedback", "project", "reference"], "index": True,
                               "buttons": ["Save", "Cancel"]}
    assert "\n  type: project\n" in memory["draft_type"]  # the select writes metadata.type
    assert memory["bad_name"]["notice"]["kind"] == "notice error" and memory["bad_name"]["calls"] == 8  # nothing sent
    method, path, body = memory["created"]["call"]
    assert (method, path, body["file"], body["sha256"], body["index"]) == ("PUT", "/ui/api/memory/file", "fresh.md", None, True)
    assert body["text"].startswith("---\nname: new-item\n") and "  type: project\n" in body["text"]
    assert memory["created"]["notice"]["text"] == "Created fresh.md."


def test_the_select_opens_the_project_in_another_directory(memory):
    other = memory["other_store"]
    assert other["read"] == "/ui/api/memory?store=%2Fhome%2Fme%2F.claude-work&project=-home-me-code-agents"
    assert other["sections"] == ["zsh", "MEMORY.md"]
    assert other["buttons"] == ["Edit", "Add to MEMORY.md", "Copy to ~/.claude", "Move to ~/.claude", "Delete"]


def test_the_memory_search_matches_names_here_and_item_text_on_the_server(memory):
    assert memory["search_pending"]["list"] == ["Memory (2)", "Searching…"]
    assert memory["search_text"] == {"list": ["Memory (2)", "Outside projects [in text]"], "count": "1 of 2", "query": "needle"}


def test_leaving_the_tab_asks_about_unsaved_text_and_then_lets_the_page_close(memory):
    assert memory["leave"] == {"guarded": True, "asks": 1, "asked": "Discard unsaved changes?", "guarded_after": False}


def test_codex_memory_is_plain_text_and_a_new_file_starts_empty():
    codex = run("memory_codex")
    assert codex["sections"] == ["facts.md"] and codex["pre"] == ["# not *rendered*\n"] and codex["headings"] == 1
    assert codex["toc"] == ["facts.md"]  # no index groups, no MEMORY.md entry
    assert codex["buttons"] == ["Edit", "Delete"]  # no copy targets, no Add to MEMORY.md
    assert codex["draft"] == {"first": "New item", "selects": 0, "inputs": 1, "file": "new-note.md", "text": ""}
    method, path, body = codex["created"]
    assert (method, path, body["file"], body["text"], body["sha256"], body["index"]) == (
        "PUT", "/ui/api/memory/file", "facts.txt", "", None, False)


# --- the Work map tab ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def workmap_layout():
    return run_sync("workmap_layout")  # times in UTC


def test_the_work_map_lays_out_top_down_with_the_goal_last(workmap_layout):
    # Layers by dependency: a node sits below everything it follows; the goal is alone in the last layer.
    assert workmap_layout["layers"] == [["build", "old", "triage"], ["audit", "decide", "fix", "port"], ["docs"], ["goal"]]
    # A long edge passes an empty lane in each layer it crosses, so it never runs through a card; so does
    # an edge that places nothing, such as docs superseding old two layers up.
    assert workmap_layout["via"]["docs|build|depends_on"] == 1 and workmap_layout["lanes"] == [0, 3, 4, 0]
    assert workmap_layout["via"]["docs|old|supersedes"] == 1
    # The goal stores no edge: every live node nothing follows leads to it by a derived connector; old is
    # set aside, so no connector leaves it and no lane is laid for one (the page never drew it).
    assert workmap_layout["derived"] == [["check-fix", "goal"], ["triage-check", "goal"], ["audit", "goal"], ["docs", "goal"],
                                         ["port", "goal"]]
    assert workmap_layout["cycle"] == [["p", "r"]]  # a damaged map with a cycle still draws every node
    assert workmap_layout["empty"] == {"layers": [], "layer": {}, "docked": {}, "via": {}, "derived": [], "crossings": 0,
                                       "gaps": [], "tight": [], "least": [], "heads": [], "width": 0, "foot": 0,
                                       "head": 0, "beside": {}}


def test_a_lane_is_never_a_node_and_a_map_too_large_is_not_laid_out(workmap_layout):
    # A lane's id has an underscore, which no node id may have: a node named like a lane is drawn as a node.
    assert workmap_layout["lane_ids"] == ["wm_lane_"]
    assert workmap_layout["lookalike"] == {"layers": [["a", "wm-lane-0"], ["b"], ["c"]], "lanes": ["wm_lane_0"]}
    assert workmap_layout["omitted"] == {"nodes": 401, "lanes": 0}


def test_a_verifier_docks_under_the_node_it_checks_unless_it_follows_a_node_beside_it(workmap_layout):
    assert workmap_layout["docked"] == {"check-fix": "fix", "triage-check": "triage"}
    assert workmap_layout["trays"] == {"fix": ["check-fix"], "triage": ["triage-check"]}
    # v verifies a but also depends on b, in a's layer: docked, it would sit level with what it follows.
    assert workmap_layout["own"] == {"layers": [["a", "b"], ["v"]], "docked": {}}
    # A node named constructor is a node like any other: no lookup finds an inherited property.
    assert workmap_layout["named"] == {"docked": False, "layer": ["a", "constructor"], "inherited": False}


@pytest.fixture(scope="module")
def workmap_routes():
    return run_sync("workmap_routes")


# The maps workmap_routes lays out and routes over synthetic boxes (tests/flows_ui_page_harness.mjs): the
# shape of the reviewers' copy of the release map at 125 % and at 100 %, and with the gaps its edges want;
# the harness's own map; synthetic maps of 20, 40 and 60 nodes (workmapSynth); a small map with an edge
# that climbs, one between two nodes of a layer and one between two pills of a tray; three alternatives
# joined side to side and a ring of three nodes of one layer, of which one edge runs below the layer, at
# 50, 80, 100, 125 and 160 %; a tray of four verifiers feeding one card; a tray whose verifiers hold
# edges of their own between two neighbours, and three goals in a ring of edges, at the same zooms; the
# second verification's map of attempts, docked verifiers with edges to the cards beside their group, a
# ring of three nodes in the top layer, a card fed by a tray that is not above it, and three goals in a
# ring with nothing entering the middle one, at the same zooms; and thirteen maps at 50 % with every gap
# at its least (`_least`), the live release map among them. Below 50 %, in the overview, at 20 and 30 %
# (LOW_MAPS): the reviewers' and the live release map, the harness's own map, the synthetic map of 60
# nodes and every map routed at each zoom above.
ZOOMS = [50, 80, 100, 125, 160]
LEAST_MAPS = [f"{name}_least" for name in ("release", "fixture", "synth_40", "synth_60", "beside", "tray", "goals", "attempts", "pill",
                                           "over", "live", "tall", "goals_over", "over_past", "pills_side", "pills_apart",
                                           "pills_trayed", "pill_cross")]
ROUTED_MAPS = (["release", "release_100", "release_wide", "fixture", "synth_20", "synth_40", "synth_60", "odd", "comb", "comb_wide"]
               + [f"{name}_{zoom}" for name in ("alt", "beside", "tray", "goals", "attempts", "pill", "over", "far", "goals_over",
                                                "over_past", "pills_side", "pills_apart", "pills_trayed", "pill_cross")
                  for zoom in ZOOMS]
               + LEAST_MAPS)
LOW_MAPS = [f"{name}_{zoom}" for name in ("release", "live", "fixture", "synth_60", "alt", "beside", "tray", "goals", "attempts", "pill",
                                          "over", "far", "goals_over", "over_past", "pills_side", "pills_apart", "pills_trayed",
                                          "pill_cross")
            for zoom in (20, 30)]


def test_the_release_map_is_drawn_without_a_crossing(workmap_routes):
    # The shape the owner judged on the projector: the layering allows an order without crossings, and
    # the drawing follows it, at the presentation's zoom and at 100 %.
    for name in ("release", "release_100", "release_wide"):
        assert workmap_routes[name]["crossings"] == 0 and workmap_routes[name]["drawn"] == 0, name


def test_the_order_crosses_fewer_edges_than_the_previous_layout(workmap_routes):
    # 2916138f's order crossed 13, 56 and 105 times on these maps, counting only the edges it ran through
    # lanes (depends_on, verifies, derived); the new order's count includes the supersedes edges as well.
    for name, before in (("synth_20", 13), ("synth_40", 56), ("synth_60", 105)):
        assert workmap_routes[name]["crossings"] < before, name


def test_the_order_reaches_the_fewest_crossings_the_verification_found(workmap_routes):
    # The structures of four of the verification's maps: the exact minimum on the fan and the plan (by
    # dynamic programming over the permutations of neighbouring layers), on the trays the best of 300
    # random restarts; the median sweeps alone stopped at 19, 3 and 10. A layer re-sorted by its
    # neighbours where that crosses no more, sifting, and shuffled first orders get there.
    orders = workmap_routes["orders"]
    assert orders["fan"]["crossings"] == orders["fan"]["fewest"] == 17 and orders["mixed"]["crossings"] == orders["mixed"]["fewest"] == 2
    assert orders["trays"]["crossings"] <= orders["trays"]["fewest"] == 6
    # The plan of nineteen nodes: twelve shuffled first orders find one crossing, eight stop at two.
    assert orders["plan"]["crossings"] <= orders["plan"]["fewest"] == 1


def test_the_drawing_crosses_exactly_where_the_order_does(workmap_routes):
    # Between two layers every curve of a zone runs between the same heights with the same pull, staggered
    # by levels that keep each pair crossing as its ends say: the curves add no crossing of their own.
    # The order counts the edges between nodes of one layer as well, and the drawing matches it at every
    # zoom: neighbours join side to side, where nothing runs, and an edge between two that are not
    # neighbours runs below the layer, past the edges down from the nodes between, which it crosses.
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["drawn"] == workmap_routes[name]["crossings"], name
    assert workmap_routes["odd"]["kinds"] == {"down": 5, "side": 1, "tray": 1}
    # Two edges side to side between one pair of neighbours whose ends come in opposite orders on the two
    # sides (the upper pill to the other's pill, the lower pill to the other's card) cross once, and the
    # order counts that crossing.
    for zoom in ZOOMS:
        cross = workmap_routes[f"pill_cross_{zoom}"]
        assert cross["kinds"] == {"down": 4, "side": 2} and cross["drawn"] == cross["crossings"] == 1, zoom
    for zoom in ZOOMS:
        assert workmap_routes[f"alt_{zoom}"]["kinds"] == {"down": 10, "side": 2}
        assert workmap_routes[f"alt_{zoom}"]["crossings"] == 1  # two down edges; with both alternatives side by side, the fewest
        beside = workmap_routes[f"beside_{zoom}"]
        assert beside["kinds"] == {"down": 9, "side": 2, "dip": 1} and beside["dips"] == beside["crossings"] == 2


def test_every_pill_shows_its_line_to_a_neighbour(workmap_routes):
    # Three verifiers docked one under the other under one card all contradict its neighbour: one trunk
    # leaves the top pill and a spur from each pill below joins it, so every pill shows its line (and
    # lights it on hover). Where a trunk could cross another line (a pill between that supersedes the
    # neighbour, a pill with a second edge side to side, the card's own edge of that type, a tray with an
    # edge of its own), each pill keeps a line of its own, and the drawing crosses where the order does.
    for zoom in ZOOMS:
        side, apart, trayed = (workmap_routes[f"{name}_{zoom}"] for name in ("pills_side", "pills_apart", "pills_trayed"))
        assert side["kinds"] == {"down": 4, "side": 1} and side["side_trunks"] == 1, zoom
        assert apart["kinds"] == {"down": 10, "side": 10} and apart["side_trunks"] == 0, zoom
        assert trayed["kinds"] == {"down": 4, "tray": 1, "side": 2} and trayed["side_trunks"] == 0, zoom
        for result in (side, apart, trayed):
            assert result["drawn"] == result["crossings"], zoom
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["side_off"] == workmap_routes[name]["side_top"] == 0, name


def test_the_legend_says_one_arrow_can_stand_for_a_node_and_its_verifiers(workmap_page):
    # A trunk is one line with one arrowhead for the edges of one type from a node and the verifiers
    # docked under it into one card: the legend shows two lines joining into one hollow arrowhead.
    trunk = [item for item in workmap_page["legend"] if item["text"].startswith("one arrow for a node and its verifiers")]
    assert len(trunk) == 1 and "hollow while any is unsettled" in trunk[0]["text"]
    [[path, marker]] = trunk[0]["paths"]
    assert path.count("M") == 2 and path.endswith("H37") and marker == "url(#wm-mk-depends_on-open)"


def test_a_dip_leaves_its_feet_at_their_facing_ends_and_the_gap_bends_below_it(workmap_routes):
    # Laid out by hand: a dip from a to b past m, and an edge from a to a card beyond b. The dip leaves
    # a's foot past that edge and every curve of the gap bends below the dip, so the edge runs under it;
    # the crossings are the dip's over the edge down from m and that edge's with the one from a, as the
    # order counts them. A gap that holds a dip, or the arrowhead of an edge that climbs, keeps two
    # straight ends at every zoom.
    assert workmap_routes["dip_under"] == [2, 2, 2]
    assert workmap_routes["beside_100"]["heads"] == [1, 2, 1] and 2 in workmap_routes["fixture"]["heads"]
    assert workmap_routes["release"]["heads"] == [1] * 5


def test_curves_that_run_the_same_way_are_staggered_even_where_others_cross(workmap_routes):
    # Two curves of one gap whose spans overlap, that run the same way and keep their order, never share
    # a level, whether or not other curves cross there: their nearly flat middles would lie on one line.
    # Staggered by the rule (the one whose top is further along runs higher) they never meet, and a pair
    # that runs the same way and crosses meets once (the drawn counts above).
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["flat"] == 0, name


def test_an_edge_below_the_last_layer_stays_in_the_room_kept_under_it(workmap_routes):
    # Three goals in a ring: one edge between them is not between neighbours and dips below the last
    # layer, which keeps room for it (data-foot), so nothing runs below the map's own height.
    for zoom in ZOOMS:
        goals = workmap_routes[f"goals_{zoom}"]
        assert goals["kinds"]["dip"] == 1 and goals["foot_room"] == 1, zoom
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["below"] == 0, name


def test_the_side_with_more_cards_comes_first(workmap_routes):
    # A map wider than the canvas opens at its left edge, so the layout turns a picture whose cards lean
    # right round (it crosses and runs straight just as much): on average the cards lie left of the
    # middle or on it. The fan of the verification leaned right and lost two more cards off the canvas.
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["lean"] <= 0.5, name
    assert all(order["lean"] <= 0.5 for order in workmap_routes["orders"].values())


def test_no_edge_passes_through_a_card_a_pill_or_a_tray(workmap_routes):
    # An edge inside one tray runs round its right edge with a reach and a bulge that scale with the zoom
    # and give way before the next entry: the neighbours stay clear down to 50 %.
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["inside"] == [], name
    assert all(workmap_routes[f"tray_{zoom}"]["kinds"]["tray"] == 2 for zoom in ZOOMS)


def test_every_edge_is_one_smooth_curve_through_its_lanes(workmap_routes):
    # Every cubic leaves the point before it and meets the step after it vertically (level inside a
    # tray and between neighbours side to side): an edge from a docked verifier leaves its tray's foot
    # straight down, without a curl, and a long edge passes each lane without a corner.
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["smooth"] <= 0.01, name


def test_every_arrow_ends_in_a_straight_vertical_piece(workmap_routes):
    # The last step of every edge is straight for at least 12 px at every zoom, vertical (an edge inside
    # one tray or side to side ends level with the box it enters), so the arrowhead lies along the line:
    # its angle and the angle where the curve meets the straight piece stay within 3 degrees, so no turn
    # lies within the last 12 px. That holds at 50 % with every gap at its least, where a gap keeps its
    # straight end, a px either side and the least bend apart from what scales. From 50 % no edge goes
    # without its arrowhead.
    for name in ROUTED_MAPS:
        result = workmap_routes[name]
        assert result["shortest"] >= 12 and result["steepest"] <= 3 and result["joint"] <= 3, name
        assert result["bare"] == {}, name
    assert all(workmap_routes[name]["shortest"] >= 12 for name in LEAST_MAPS)


def test_below_half_size_edges_keep_clear_of_the_cards_and_drop_the_heads_they_cannot_hold(workmap_routes):
    # The overview at 20 and 30 %, its pills without their 24 px floor: the edges still keep out of every
    # card, pill and tray, cross only where the order does, run as one smooth curve and stay within the
    # map. The room between neighbours (28 px at 100 %, 48 beside a pill) and right of a tray (36) scales,
    # so it is shorter than the 12 px straight end: an edge side to side then keeps within it (3.6 px
    # between two cards at 20 %), its straight end taking two thirds of it after a turn, and an edge
    # inside a tray takes the reach its room leaves, so neither runs back into the box it leaves or into
    # the next entry; one whose straight end is shorter than its arrowhead (WM_GEOM.head and a px) goes
    # without it. Every arrowhead drawn still lies on a straight piece at least that long.
    # Ends along one side sit WM_GEOM.portGap times the zoom apart, closer than an arrowhead is wide, so
    # their spacing is not checked here.
    _, script, _ = page_parts()
    head = int(re.search(r"stub: 12, head: (\d+),", script).group(1)) + 1
    for name in LOW_MAPS:
        result = workmap_routes[name]
        assert result["inside"] == [] and result["drawn"] == result["crossings"], name
        assert result["smooth"] <= 0.01 and result["below"] == result["above"] == 0 and result["flat"] == 0, name
        assert result["misordered"] == [] and result["foot"] == [] and result["side_off"] == result["side_top"] == 0, name
        assert result["shortest"] >= head and result["steepest"] <= 3 and result["joint"] <= 3, name
        assert set(result["bare"]) <= {"side", "tray"}, name
    # The release map's shape crosses nothing at 20 % either, and the maps with edges between neighbours
    # or inside a tray show the rule at work.
    assert workmap_routes["release_20"]["drawn"] == 0
    assert workmap_routes["live_20"]["bare"] == {"side": 4} and workmap_routes["tray_20"]["bare"] == {"tray": 2}
    assert workmap_routes["attempts_20"]["bare"] == {"side": 7} and workmap_routes["attempts_30"]["bare"] == {"side": 6}


def test_ends_are_spread_along_a_side_in_the_order_of_their_other_ends(workmap_routes):
    # Incoming ends spread along a card's top and outgoing ones along its group's foot, in the horizontal
    # order of the nodes or lanes at their other ends, so no two cross at the card; distinct arrowheads.
    # Ends sit WM_GEOM.portGap (28 px) apart where a side has room, scaled with the zoom (14 px at 50 %),
    # closer only on a crowded side: at 50 % the live map's review card takes nine, 12 px apart, still the
    # arrowhead's 10 px and a px either side.
    for name in ROUTED_MAPS:
        closest = workmap_routes[name]["closest"]  # none where no side holds two ends
        least = 12 if name.endswith(("_50", "_least")) else 20
        assert workmap_routes[name]["misordered"] == [] and (closest is None or closest >= least), name


def test_edges_between_two_boxes_run_straight_side_by_side(workmap_routes):
    # A tray of four verifiers whose node and verifiers one card follows: each foot end aims at the top
    # end it runs to and that end back at it, so the five edges run straight down, not as five S-curves
    # in lockstep; and no curve anywhere runs a few px across where its end could move onto the line.
    for name in ("comb", "comb_wide"):
        assert workmap_routes[name]["bent"] == 0, name
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["jogs"] == 0, name


def test_edges_from_a_docked_verifier_leave_the_foot_of_its_tray(workmap_routes):
    for name in ROUTED_MAPS:
        assert workmap_routes[name]["foot"] == [], name
    # A verifier that follows nothing but the node it checks docks; one with another input is a card of
    # its own, a layer lower, so no edge has to enter a tray.
    assert workmap_routes["docking"] == {"docked": {"w": "b"}, "layers": [["a"], ["b"], ["v"]]}


def test_the_layout_places_within_the_widest_layer_with_gaps_the_stylesheet_draws(workmap_routes):
    _, script, style = page_parts()
    geom = re.search(r"const WM_GEOM = \{(.*?)\};", script, re.S).group(1)
    low, high = (int(value) for value in re.search(r"gap: \{ min: (\d+), max: (\d+),", geom).groups())
    for name in ROUTED_MAPS:
        result = workmap_routes[name]
        assert result["spacing"] >= 0 and result["width"] == result["packed"], name  # placing never widens the map
        assert all(low <= gap <= high for gap in result["gaps"] + result["tight"]), name
        assert all(least <= tight <= gap for least, tight, gap in zip(result["least"], result["tight"], result["gaps"])), name
    # Each gap's tens and ones have a rule for the gaps the edges want and for those within the budget.
    # The straight end's 12 px and a px either side (26 where the gap holds a second straight end) stay
    # fixed at every zoom, and so do the least bend's 4 px below 100 % (they scale above it); the rest
    # scales. Every digit of an entry's offset has its rule. The widths the layout places by are the
    # stylesheet's.
    for digits, prefix in (("g", ".wm-layer[data-gap]"), ("t", ".wm-stage[data-tight] .wm-layer[data-gap]")):
        assert (f"{prefix} {{ margin-top: calc(14px + max(4px, 4px * var(--k))\n"
                f"  + (var(--{digits}1, 0) * 10 + var(--{digits}0, 0) - 18) * 1px * var(--k)); }}") in style
        assert (f'{prefix}[data-heads="2"] {{ margin-top: calc(26px + max(4px, 4px * var(--k))\n'
                f"  + (var(--{digits}1, 0) * 10 + var(--{digits}0, 0) - 30) * 1px * var(--k)); }}") in style
        for digit in range(1, 10):
            assert f'[data-{digits}0="{digit}"] {{ --{digits}0: {digit}; }}' in style
        for digit in range(1, high // 10 + 1):
            assert f'[data-{digits}1="{digit}"] {{ --{digits}1: {digit}; }}' in style
    for level in (1, 2, 3):  # room over the first layer for the edges over it, as under the last for dips
        assert f'.wm-layer[data-head="{level}"] {{ margin-top: calc(15px + {1 + 5 * level}px * var(--k)); }}' in style
    for place in range(5):
        for digit in range(1, 10):
            assert f'[data-x{place}="{digit}"] {{ --x{place}: {digit}; }}' in style
    assert "card: 232, goal: 528" in geom
    assert ".wm-group { --node-w: calc(232px * var(--k));" in style and '.wm-group[data-kind="goal"] { --node-w: calc(528px * var(--k)); }' in style


def test_the_gaps_keep_a_tall_map_within_the_height_of_the_layout_before(workmap_routes):
    # The gaps within the budget take at most 26 px each together, unless their least takes more: the
    # straight end, a px either side, the least bend and 6 px for each level of curves that run the same
    # way, so they never merge. Twelve rounds of a fan out and back in stack four such levels in every
    # gap: there every gap is at its least, and the map is taller than with the uniform 28 px of the
    # layout before by that excess, scaled; a map whose least fits keeps within the budget. Below 100 %
    # a gap keeps its first 18 px (straight end and least bend) at every zoom, so at 50 % a gap at the
    # budget's 26 px is 22 px tall where the layout before had 14. Fit uses the gaps the edges want only
    # where the map shows whole with them too.
    tall = workmap_routes["tall"]
    assert tall["layers"] == 13 and tall["budget"] == 26 * 12 < tall["least"] == tall["tight"] < tall["wanted"]
    excess, gaps = tall["least"] - tall["budget"], tall["layers"] - 1
    (low, before_low), (at_100, before_100), (high, before_high) = tall["drawn"]
    assert at_100 <= before_100 + excess and high <= before_high + 1.6 * excess
    assert low <= before_low + (22 - 14) * gaps + 0.5 * excess
    for name in ROUTED_MAPS:
        result = workmap_routes[name]
        assert sum(result["tight"]) <= max(26 * len(result["tight"]), sum(result["least"])), name


def test_the_edges_of_one_group_into_one_card_are_one_trunk(workmap_routes):
    # A review card that waits for a node and its four docked verifiers, under none of them: the five edges
    # leave the tray's foot as one trunk with one arrowhead, hollow while one of them still holds the card
    # back (the node is settled, its verifiers are not), instead of five bends side by side; the trunk
    # names every start, so hovering a pill lights it, and it is on the critical path when any of its
    # edges is (here a verifier's, not the node's).
    assert workmap_routes["trunks"][0] == {"start": "h", "starts": ["h", "v1", "v2", "v3", "v4"], "keys": 5,
                                           "marker": "depends_on-open", "path": True}
    assert all(trunk["keys"] == 1 for trunk in workmap_routes["trunks"][1:])
    # Placed as the one line it is drawn as, the trunk runs straight down: the card sits under the tray.
    for zoom in ZOOMS:
        far = workmap_routes[f"far_{zoom}"]
        assert far["kinds"] == {"down": 11} and far["bent"] == 0 and far["drawn"] == far["crossings"] == 0, zoom
    # The tray of four into one card: one trunk where there were five edges.
    assert workmap_routes["comb"]["kinds"] == {"down": 3}


def test_a_chain_of_attempts_and_a_docked_verifier_join_their_neighbours_side_to_side(workmap_routes):
    # The second verification's map of attempts: a detour (an edge between two of a layer that are not
    # neighbours) counts as two crossings in the order, so both chains of three attempts keep their order
    # and every one of the seven edges between nodes of one layer joins neighbours side to side, the
    # docked verifier's from its pill, at no more crossings than the order allowed before (9).
    for zoom in ZOOMS:
        attempts = workmap_routes[f"attempts_{zoom}"]
        assert attempts["kinds"] == {"down": 26, "side": 7} and attempts["drawn"] == attempts["crossings"] == 9, zoom
        # Docked verifiers with edges to the cards on either side of their group, two into one: side to
        # side from the pill, out of its own tray only, turning in the room kept between the groups (at
        # least 8 px wide at 50 %), the two into one card not crossing, the straight end level and 12 px
        # long at every zoom.
        pill = workmap_routes[f"pill_{zoom}"]
        assert pill["kinds"] == {"down": 6, "side": 3} and pill["inside"] == [] and pill["shortest"] >= 12, zoom
        assert pill["drawn"] == pill["crossings"] == 0 and pill["turn"] >= 8, zoom
        assert pill["tray_run"] <= 7, zoom  # the tray's right padding only: none runs across its comb


def test_an_edge_between_two_that_are_not_neighbours_runs_over_the_layer_where_nothing_enters(workmap_routes):
    # Three nodes of the top layer in a ring: the edge between the two that are not neighbours runs over
    # the layer, where it crosses nothing, with its arrowhead down, in the room kept over the first layer;
    # a ring under a node runs under its layer instead, crossing the edges down, as the order counts.
    for zoom in ZOOMS:
        over = workmap_routes[f"over_{zoom}"]
        assert over["kinds"] == {"side": 2, "over": 1, "down": 6} and over["head_room"] == 1, zoom
        assert over["drawn"] == over["crossings"] == 0 and over["inside"] == [] and over["below"] == over["above"] == 0, zoom
        assert workmap_routes[f"beside_{zoom}"]["kinds"]["dip"] == 1, zoom
        # Three goals in a ring, nothing entering the middle one: over the last layer, past the curves into
        # the other two, which end their bends above it.
        goals = workmap_routes[f"goals_over_{zoom}"]
        assert goals["kinds"] == {"down": 2, "side": 2, "over": 1} and goals["drawn"] == goals["crossings"] == 0, zoom
        # The gap over the layer holds the arch: its straight end, its height and a clearance, so the arch
        # stays 4 px and more under the row above at every zoom.
        assert goals["arch_room"] >= 4, zoom
        # Four nodes, wider together than the goal they feed: the curve from the one over the middle goal
        # passes over the arch's end, in a gap planned for both, and ends its bend 3 px and more above
        # the arch's highest point, so the two never touch.
        past = workmap_routes[f"over_past_{zoom}"]
        assert past["kinds"] == {"down": 5, "side": 2, "over": 1} and past["drawn"] == past["crossings"] == 0, zoom
        assert past["over_clear"] >= 3 and past["arch_room"] >= 4, zoom


def test_one_added_node_keeps_the_other_rows_their_order_and_their_side(workmap_routes):
    # Maps grown by one node of each kind they grow by (on the live map a further attempt, one with two
    # verifiers, a verifier, an attempt on another line, a stage after the docs; further attempts and
    # verifiers on the map of attempts and on the release map of thirty-six nodes), laid out from the
    # layout before them: every other row keeps its order, no card moves more than one place, none
    # leaves the order of the others (`moved`) or turns round with them (`turned`), and the map crosses
    # no more than the same map opened afresh. Each step of the search from the previous places decides
    # one of them: the sweeps from there, upward as well as downward, and the fewest cards moved among
    # equal crossings (a further decision); a new node guessed beside the node it supersedes (a further
    # audit, a further readiness); the side kept (a verifier of a node set aside, a further launch); the
    # orders from the other first orders, where they move no more cards (a launch on another line); and
    # each order settled toward the previous places, the way round that moves fewer (a further design).
    grow = workmap_routes["grow"]
    for kind, grown in grow.items():
        assert grown["slot"] <= 1, kind
        if kind in ("review", "design", "review701"):
            continue
        assert grown["reordered"] == grown["moved"] == grown["turned"] == 0, kind
        assert grown["crossings"] <= grown["fresh"], kind
    # A further review on the map of attempts moves one card one place, at the crossings opened afresh.
    assert grow["review"]["moved"] == 1 and grow["review"]["crossings"] <= grow["review"]["fresh"]
    # Where moving no card costs one crossing more than the map opened afresh, no card moves: a further
    # design, and a verifier of the #701 review, which another first order draws without the crossing by
    # moving six cards.
    for kind in ("design", "review701"):
        assert grow[kind]["moved"] == 0 and grow[kind]["crossings"] == grow[kind]["fresh"] + 1, kind


def test_curves_that_run_the_same_way_keep_six_px_a_level(workmap_routes):
    # A zone of curves that run the same way gets at least WM_GEOM.levelLeast (6 px) of height for each
    # level above the first, within the budget too, so at 50 % with every gap at its least two such
    # curves still lie more than 1.5 px apart where they run nearly level; zones of more levels than a
    # gap of 56 px holds (the 60-node map) are the limit.
    for name in LEAST_MAPS:
        step = workmap_routes[name]["level_step"]
        assert step is None or step >= 1.5 or name == "synth_60_least", name
    # Those zones take the whole gap of 56 px.
    assert 56 in workmap_routes["synth_60_least"]["least"]
    for name in ("release_100", "attempts_100", "far_100", *(f"over_past_{zoom}" for zoom in ZOOMS)):
        assert workmap_routes[name]["level_step"] is None or workmap_routes[name]["level_step"] >= 0.4 * 6, name
    # A gap wants WM_GEOM.level (8 px) for every level of its zones, however many: the first gap of the
    # live map, under short cards, holds a zone of seven levels and wants 26 px (counting four, 22).
    assert workmap_routes["live_least"]["levels"][0] == 7 and workmap_routes["live_least"]["gaps"][0] == 26


def test_the_layout_reads_structure_only_and_lays_out_the_largest_map_in_time(workmap_routes):
    # Statuses change on every poll; the layout, read from ids, kinds, which nodes are set aside and edges
    # only, does not. A node set aside sends no derived connector to the goal (none is drawn from it, so
    # none is laid out), so setting one aside is a change of structure and lays the map out again.
    assert workmap_routes["stable"] is True
    aside = workmap_routes["aside"]
    assert "old" not in aside["derived"] and "old" in aside["awake"] and aside["structure"] is True
    assert workmap_routes["large"]["drawn"] and workmap_routes["large"]["nodes"] == 400
    assert workmap_routes["large"]["ms"] < 1000  # about 180 ms here; a few times that catches a regression


def test_the_view_derives_categories_who_acts_and_the_critical_path(workmap_layout):
    layout = workmap_layout
    # The ready decision is the owner's: it waits for you, apart from what needs the orchestrator.
    assert layout["counts"] == {"you": 1, "action": 2, "running": 2, "ready": 0, "waiting": 1, "done": 2, "blocked": 1,
                                "aside": 1}
    assert layout["categories"]["decide"] == "you" and layout["categories"]["port"] == "blocked"
    assert layout["categories"]["old"] == "aside"  # stuck is not set aside
    assert layout["who"] == {"decide": "you", "fix": "checking", "audit": "orchestrator"}
    assert layout["reasons"] == {"decide": "decision ready to take", "fix": "V2 of V3 needed, checked by check-fix",
                                 "audit": "partial result, 1 of 3 checks failed"}
    # Two stages remain on the heaviest path; the goal waits on the decision, the running stage and,
    # for the node being checked, the verifier that checks it.
    chain = layout["chain"]
    assert chain["length"] == 2 and chain["band"] == ["decide", "fix", "check-fix", "build", "docs"]
    assert chain["frontier"] == ["decide", "check-fix", "build"]
    assert "docs|goal|derived" in chain["edges"] and "port|triage|depends_on" not in chain["edges"]


def test_a_verdict_is_the_one_the_store_recorded_on_the_result_the_target_holds(workmap_layout):
    # pending: prepared or planned. clean and found: recorded on the target's current result. older: the
    # verdict, or the pin, is about another result, a running verifier's pin included (no verdict on the
    # current result is coming). none: nothing recorded, whatever the findings say.
    assert workmap_layout["verdicts"] == ["pending", "pending", "clean", "found", "older", "older", "none", "none", "withdrawn",
                                          "older"]


def test_who_acts_counts_only_a_verifier_given_the_result_the_node_holds(workmap_layout):
    scenes = workmap_layout["scenes"]
    assert scenes["checking"] == ["checking", "V2 of V3 needed, checked by w"]
    # A verifier running on an older result checks nothing the node holds; one that is only ready is the
    # orchestrator's next step, and the reason names it.
    assert scenes["older_pin"] == ["orchestrator", "V2 of V3 needed: w checks an older result"]
    assert scenes["ready"] == ["orchestrator", "V2 of V3 needed: start its verifier w"]
    assert scenes["disputed"] == ["checking", "disputed, checked by w"]
    assert scenes["closed"] == 0  # a closed map asks nobody: the store takes nothing more on it


def test_a_node_done_outside_the_map_says_so_and_who_acts_on_it(workmap_layout):
    done = workmap_layout["done"]
    assert done["word"] == "done outside" and done["category"] == "done" and done["settled_who"] is None
    assert done["state"] == ("Done outside the map: Merged by hand (IEZhu/Agents#912). No worker's result backs it; "
                             "its dependants build on it.")
    # Raised to critical afterwards: no verifier can check it, so only the owner's V4 settles it.
    assert done["below"].endswith("No worker's result backs it; its dependants wait for V3.")
    assert done["who"] == "you"
    assert done["next"] == ("Who acts: you: a critical node done outside the map settles only when it is marked done "
                            "again with the owner's V4.")
    assert done["reason"] == "V0 of V3 needed: done again with your V4"
    # Review of #1077: a verifier of a done node is never ready and gives it no verdict, so neither a planned
    # one nor one running on an older result sends it to the orchestrator or names that result.
    assert done["verifiers"] == [["you", "V0 of V3 needed: done again with your V4"]] * 2
    # Needing V3 for its complexity, not its risk: the orchestrator's step, with the owner's V4.
    assert done["high"] == ["orchestrator", "V0 of V3 needed: done again with your V4",
                            "Who acts: the orchestrator: mark it done again with the owner's V4, or set it back to "
                            "planned for a new attempt."]
    assert done["settles"] == [" Done outside the map, which settles a routine node at any level.",
                               " Done outside the map, which settles a load-bearing node at any level.", "", "",
                               " Accepted, which settles a routine node at any level."]


def test_a_node_that_needs_attention_names_acceptance_only_when_it_holds_a_result(workmap_layout):
    accept = "Who acts: the orchestrator: a new attempt, acceptance with a reason when its result stands"
    held, critical, empty = workmap_layout["attention_next"]
    assert held == f"{accept}, or setting it aside."
    assert critical == f"{accept} (a critical node only with the owner's V4), or setting it aside."
    assert "acceptance" not in empty


def test_status_words_level_badges_and_links(workmap_layout):
    layout = workmap_layout
    assert layout["words"] == ["open", "running", "needs attention", "superseded"] and layout["closed_goal"] == "closed"
    assert layout["closed_prepared"] == "prepared"  # nothing runs on a closed map
    # A level reached is a filled box, one still needed an outlined "→V3"; with nothing reached one box says both.
    assert layout["badges"] == [["met", [["met", "V2"]]], ["gap", [["met", "V2"], ["target", "→V3"]]],
                                ["target", [["target", "V0→V2"]]], ["target", [["target", "V0→V2"]]], None, None]
    assert layout["level_sentences"] == [
        "nothing established yet (the result is partial)", "nothing established yet (the worker reported a failure)",
        "nothing established yet (the worker asks a question)", "nothing established yet (1 check failed)",
        "no result yet", "the worker's own checks passed (self-reported; the server reruns nothing)"]
    assert layout["invalid"] == ["2/5 invalid", "5/5 invalid", "7 invalid"]  # past the limit, no limit
    assert layout["ages"] == ["0m", "13m", "2h 5m", "3d"]
    assert layout["when"] == ["09:05", "11-18 20:40", "2025-11-18 20:40"]  # a history row dated unless today's
    # A part that cannot be decoded stays an id, one no map has: the link never reads as the bare #workmap.
    assert layout["links"] == [{"workspace": "", "task": ""}, {"workspace": "", "task": "task:1"},
                               {"workspace": "ws-1", "task": "task:1"}, {"workspace": "ws", "task": "%E0%A4%A"}, None, None]
    assert layout["hashes"] == ["#workmap/ws-1/task%3A1", "#workmap/a%2Fb"]
    assert layout["latest"] == {"workspace": "ws-1", "task": "task:1"}  # the open map, though a closed one changed later


@pytest.fixture(scope="module")
def workmap_page():
    return run_sync("workmap")  # times in UTC


def test_a_bare_work_map_link_opens_the_open_map_changed_last_and_says_so(workmap_page):
    opened = workmap_page["opened"]
    assert opened["tabs"][-1] == "true" and opened["main_hidden"] and not opened["page_hidden"]
    assert opened["landing_hidden"] and opened["state"] == "ready"
    assert opened["requests"] == ["/ui/api/workmap/maps", "/ui/api/workmap/map?task_id=task%3A1&workspace=ws-1"]
    assert opened["url"] == "/ui#workmap/ws-1/task%3A1"  # the address bar keeps the map's own link
    assert opened["picker"] == [
        ["agents (1 older not listed)", [["Ship the demo · task:1", True]]],
        ["other", [["Other work · task:2", False]]]]
    # Two maps are open: the line beside the select says which one the link chose, and the select is rung.
    assert opened["pick"] == ["Opened the map changed last, 1 of 2 open", False, True]
    assert opened["polls"] == 1


def test_the_summary_keeps_one_row_of_slots_with_waiting_for_you_first(workmap_page):
    opened = workmap_page["opened"]
    assert (opened["goal"], opened["flag"]) == ("Ship the demo", "open")
    assert re.fullmatch(r"task:1 in agents · revision 9 · last change 10:00 \(.+ ago\): docs, old · updates every 5 s",
                        opened["ids"])
    assert opened["progress"] == "2 of 10 settled" and opened["path"] == "Critical path: 2 stages left"
    assert opened["path_title"].startswith("The goal waits on decide, check-fix, build now: their cards are underlined.")
    assert opened["bar"] == "1 waiting for you, 2 needs attention, 2 running, 0 ready, 1 waiting, 2 done, 1 blocked"
    # A tile and its slot use one term and count the same nodes.
    assert opened["tiles"] == [["you", "1 waiting for you"], ["action", "2 needs attention"], ["running", "2 running"],
                               ["waiting", "1 waiting"], ["done", "2 done"], ["blocked", "1 blocked"], ["aside", "1 set aside"]]
    slots = {slot["list"]: slot for slot in opened["slots"]}
    assert [slot["list"] for slot in opened["slots"]] == ["you", "attn", "run", "next"]  # always all four
    assert slots["you"]["label"] == "Waiting for you (1)" and slots["you"]["chips"] == ["decide   decision ready to take"]
    # Needs attention names ids only, so a row holds several; each chip's tooltip says why.
    assert slots["attn"]["label"] == "Needs attention (2)" and slots["attn"]["chips"] == ["audit", "fix"]
    assert slots["attn"]["titles"] == ["Audit the release (needs attention): partial result, 1 of 3 checks failed",
                                       "Fix the bug (validated): V2 of V3 needed, checked by check-fix"]
    assert slots["run"]["label"] == "Running now (2)"
    assert [re.sub(r"\d+m", "<m>", chip) for chip in slots["run"]["chips"]] == ["build   <m>", "check-fix   <m>"]  # oldest first
    assert slots["next"]["label"] == "Next (0)" and slots["next"]["none"] == ["nothing ready"]  # an empty slot still shows
    assert all(slot["more"] == [["", True]] for slot in opened["slots"])  # nothing left out: no "and N more"


def test_cards_show_who_acts_level_forms_and_docked_verdicts(workmap_page):
    cards = workmap_page["opened"]["cards"]
    assert workmap_page["opened"]["captions"] == ["Step 1 of 3", "Step 2 of 3", "Step 3 of 3", "Goal"]
    assert workmap_page["opened"]["layer_ids"] == [["build", "old", "triage"], ["audit", "decide", "fix", "port"], ["docs"], ["goal"]]
    # The owner's decision has its own encoding: data-who, a "you" badge beside the status word.
    assert cards["decide"]["who"] == "you" and cards["decide"]["text"][:3] == ["Pick the fixes", "planned", "you"]
    assert cards["decide"]["cat"] == "you" and cards["decide"]["path"] == "frontier"
    # The age has a box of its own (.wm-age); the attempt and the invalid count follow it.
    assert cards["build"]["text"][:5] == ["Build the page", "running", "13m", "attempt 2 · 1/5 invalid", "V0→V2"]
    assert cards["build"]["levels"] == [["target", "V0→V2"]] and cards["triage"]["levels"] == [["met", "V2"]]
    assert cards["fix"]["levels"] == [["met", "V2"], ["target", "→V3"]] and cards["fix"]["cat"] == "action"
    assert cards["audit"]["text"][:5] == ["Audit the release", "needs attention", "V0→V2", "1", "2"]  # failed first
    # A docked verifier names its id and shows its verdict on the target's current result: a recorded
    # clean verdict as a check, a running verifier with its turning ring and the word pending.
    assert cards["triage-check"]["pill"] and cards["triage-check"]["text"][:2] == ["triage-check", "clean"]
    assert cards["triage-check"]["discs"] == ["clean"] and cards["triage-check"]["verdict"] == "clean"
    assert cards["check-fix"]["text"][:2] == ["check-fix", "pending"] and cards["check-fix"]["discs"] == ["status"]
    assert cards["check-fix"]["text"][-1].endswith("verdict on fix's current result: pending.")
    assert cards["goal"]["text"] == ["Ship the demo", "open", "2 of 10 settled", "goal, open."]  # a goal never settles
    assert cards["old"]["text"][:2] == ["Old approach", "superseded"] and cards["old"]["cat"] == "aside"
    assert cards["docs"]["text"][3] == "after Fix the bug, Build the page, Pick the fixes · supersedes Old approach"


def test_a_chip_outlines_its_card_while_the_pointer_rests_on_it(workmap_page):
    assert workmap_page["hover"] == [True, False]


def test_the_panel_puts_the_ladder_first_and_the_full_result_in_a_dialog(workmap_page):
    record = workmap_page["node"]
    assert record["panel"] == "open" and record["hidden"] is False and record["pressed"] == "true"
    assert record["sections"][:3] == ["Verification level", "Summary", "Result"]
    assert record["fits"] == 0  # selecting a node keeps the zoom: the card stays where it was
    text = record["text"]
    for shown in ("Fix the bug", "critical risk", "Who acts: nobody yet. A clean review makes it verified; a critical or "
                  "high finding makes it disputed.", "V2 of V3 needed, checked by check-fix.", "Fix bug 1", "Fixed it",
                  "Needs V3 (critical)", "one line: submitted by the worker, not read by the orchestrator",
                  "Show full result (31 characters)", "pending", "ffffffffffff…", "the report", "validated V2 (server)",
                  "On the critical path: 2 stages to the goal.", "11-18 09:00",
                  "No pinned inputs: given by the orchestrator, provenance not recorded."):
        assert any(shown in item for item in text), shown
    assert any(re.fullmatch(r"Being checked by check-fix\. Validated at V2 since \d\d:\d\d \(20m\); its dependants wait for V3\.",
                            item) for item in text)
    assert not record["result_requested"]  # the stored text is fetched only on the click
    result = workmap_page["result"]
    assert result["open"] and result["title"] == "fix: Fix the bug" and result["note"] == "31 characters"
    assert result["text"] == "<script>alert(1)</script> <b>x</b>" and result["html_children"] == 0
    assert result["requested"] == "/ui/api/workmap/result?workspace=ws-1&task_id=task%3A1&node=fix"
    # A newer result replaced it while the answer was on its way: the text is kept under the hash of the
    # result served, so the next Show full result fetches the new one, and the dialog says so.
    assert workmap_page["stale"] == {"kept": "0" * 64,
                                     "note": "A newer result replaced this one: close this and open the new one."}


def test_the_panel_names_why_a_result_that_needed_attention_was_accepted(workmap_page):
    assert workmap_page["accepted_notices"] == [[], ["Accepted: The failed check is the finding"]]


def test_a_tile_dims_the_other_categories_and_the_theme_switch_is_remembered(workmap_page):
    # A filter whose category emptied went with its tile, the only control that cleared it.
    assert workmap_page["filter"] == ["you", "true", None, None, None]
    assert workmap_page["theme"] == ["dark", "dark", "true", None]  # Auto removes the override again


def test_present_hides_the_header_and_refits_and_whole_map_may_go_below_the_automatic_floor(workmap_page):
    present = workmap_page["present"]
    # Present refits down to the readable floor, 110 % on a 1920-px viewport, never to the automatic 75 %.
    assert present == {"page": True, "root": True, "pressed": "true", "fits": [110], "off": [False, False]}
    # Whole map, in Fit's place, refits down to WM_ZOOM.min, 20 % (50 % was Fit's floor).
    assert workmap_page["fit"] == [20]


def test_a_status_change_repaints_in_place_without_a_refit(workmap_page):
    polled = workmap_page["polled"]
    assert polled["requests"] == ["/ui/api/workmap/map?workspace=ws-1&task_id=task%3A1",
                                  "/ui/api/workmap/node?workspace=ws-1&task_id=task%3A1&node=fix"]
    assert polled["fits"] == []  # no refit: the graph keeps its scale while a status changes
    assert polled["build"]["status"] == "validated" and polled["build"]["changed"] and polled["build"]["cat"] == "done"
    assert polled["changed_cleared"] == 1  # the ring comes off after three seconds
    # The open result keeps its text and the place it was read at.
    assert polled["dialog"] == [True, "<script>alert(1)</script> <b>x</b>", 900] and polled["polls"] == 1
    assert polled["ids"].endswith("): build · updates every 5 s")  # the last commit's nodes


def test_a_new_node_refits_and_is_ringed_and_so_does_a_window_resize(workmap_page):
    # Whole map is still on, so both refit down to its floor.
    assert workmap_page["grown"]["fits"] == [20] and workmap_page["grown"]["extra"]["changed"]
    assert workmap_page["resized"] == [20]


def test_escape_closes_the_panel_and_leaving_the_tab_stops_the_polls(workmap_page):
    assert workmap_page["escaped"] == {"panel": "closed", "hidden": True, "pressed": "false", "dialog": False}
    assert workmap_page["left"] == {"page_hidden": True, "main_hidden": False, "polls": 0, "url": "/ui"}


def test_signing_out_takes_the_map_off_the_page_and_stops_its_polls():
    result = run_sync("workmap_signout")
    assert result["before"] == {"hidden": False, "cards": 11, "polls": 1,
                                "named": ["Ship the demo", "Ship the demo · task:1", "Ship the demo · task:1"]}
    after = result["after"]
    assert after["hidden"] and after["cards"] == 0 and after["polls"] == 0 and after["signin"]
    assert after["requests_later"] == after["requests"]  # nothing more is asked once signed out
    assert after["result_text"] == ""  # the closed dialog keeps no result it showed
    assert after["named"] == ["", "", "Agents-Core Settings"]  # nor do the header and the browser tab keep the map's name


def test_the_map_select_names_the_open_map_even_when_the_list_leaves_it_out():
    # The open map is older than the maps its repository lists, and the select behaves as a browser's:
    # the first option reads selected right after it was set to false, so the page decides from the
    # comparison and adds the open map's own option.
    result = run_sync("workmap_picker")
    assert result["options"] == [["other", "Other work · task:2", False], [None, "Ship the demo · task:1", True]]
    assert json.loads(result["value"]) == ["ws-1", "task:1"] and result["url"] == "/ui#workmap/ws-1/task%3A1"


def test_closed_maps_stand_in_the_archive_and_not_among_the_open_ones():
    result = run_sync("workmap_picker")
    shown, older = [None, "Ship the demo · task:1", True], ["agents (2 older not listed)", "Older work · task:old (closed)"]
    assert result["open"] == {"options": [["other", "Other work · task:2", False], shown], "button": ["Archive 1", "false", False]}
    assert result["closed"] == {"options": [[*older, False], shown], "button": ["Archive 1", "true", False]}
    assert "task_id=task%3Aold" in result["chosen"]["asked"] and result["chosen"]["button"][1] == "true"
    assert result["back"]["button"][1] == "false" and older[1] not in [text for _, text, _ in result["back"]["options"][:1]]


def test_a_linked_map_whose_read_failed_for_a_while_is_asked_for_again_not_the_latest():
    result = run_sync("workmap_retry")
    assert result["failed"]["state"] == "error"
    assert "/ui/api/workmap/map?task_id=task%3A2&workspace=ws-2" in result["failed"]["requests"]
    assert result["retried"]["state"] == "ready" and result["retried"]["url"] == "/ui#workmap/ws-2/task%3A2"
    assert "/ui/api/workmap/map?task_id=task%3A2&workspace=ws-2" in result["retried"]["requests"]
    assert not any("task_id=task%3A1" in request for request in result["retried"]["requests"])


def test_a_map_chosen_while_a_failed_one_is_still_wanted_is_the_one_that_opens():
    # The reader follows a link to task:1 after task:2's read failed, and the next poll comes while
    # task:1's read is on its way: the poll asks for task:1 again instead of task:2, the map that failed.
    result = run_sync("workmap_choice")
    assert result["state"] == "ready" and result["url"] == "/ui#workmap/ws-1/task%3A1"
    assert result["reads"] == ["/ui/api/workmap/map?task_id=task%3A1&workspace=ws-1"] * 2


@pytest.fixture(scope="module")
def workmap_link():
    return run_sync("workmap_link")


def test_a_link_that_names_its_map_opens_that_one_though_another_open_map_changed_later(workmap_link):
    opened = workmap_link["opened"]
    assert opened["reads"] == ["task_id=task%3A2"]  # the only map the page asked for: task:1 changed later
    assert (opened["state"], opened["title"], opened["url"]) == ("ready", "Other work", "/ui#workmap/ws-2/task%3A2")
    assert json.loads(opened["select"]) == ["ws-2", "task:2"] and opened["note"] == ""


@pytest.mark.parametrize("step, title, url", [
    ("followed", "Ship the demo", "/ui#workmap/ws-1/task%3A1"),
    # The link names the map shown last, but another tab, or another page over the Work map, is on screen.
    ("from_tab", "Other work", "/ui#workmap/ws-2/task%3A2"),
    ("from_landing", "Other work", "/ui#workmap/ws-2/task%3A2"),
    # A link back to the map on screen while an earlier link's map is on its way: the last link wins.
    ("last_link", "Other work", "/ui#workmap/ws-2/task%3A2"),
])
def test_a_page_that_is_open_changes_to_the_map_of_the_link_that_is_followed(workmap_link, step, title, url):
    before, shown = workmap_link["left" if step == "from_tab" else "covered"], workmap_link[step]
    assert not before["on_screen"]
    assert (shown["on_screen"], shown["state"], shown["title"], shown["url"]) == (True, "ready", title, url)


def test_a_link_that_names_only_the_task_of_the_map_on_screen_keeps_that_map(workmap_link):
    kept = workmap_link["same_task"]
    assert kept["reads"] == [] and (kept["state"], kept["url"]) == ("ready", "/ui#workmap/ws-2/task%3A2")


def test_an_id_no_repository_holds_is_said_to_be_unknown_and_no_other_map_opens(workmap_link):
    unknown = workmap_link["unknown"]
    assert (unknown["state"], unknown["named"], unknown["where"]) == ("missing", "thread-0badc0de", "any registered repository")
    # The map that was on screen is gone, with its name and its note; the list is there to choose from.
    assert unknown["title"] == "" and unknown["note"] == "" and unknown["tab"] == "Agents-Core Settings"
    assert unknown["list"] and unknown["hint"] and unknown["select"] == ""
    assert unknown["options"] == [["Choose a map", True], ["Ship the demo · task:1", False], ["Other work · task:2", False]]
    # Seven polls later it still says so: they asked for that map alone, and left the select as it was.
    later = workmap_link["unknown_later"]
    assert later["state"] == "missing" and later["reads"] == ["task_id=thread-0badc0de"] and workmap_link["select_kept"]
    # Another tab and back again: the page waits for that map still, and opens no other.
    back = workmap_link["unknown_back"]
    assert (back["on_screen"], back["state"], back["named"], back["title"]) == (True, "missing", "thread-0badc0de", "")
    there = workmap_link["unknown_there"]  # a link that names the repository too
    assert (there["state"], there["where"]) == ("missing", "its repository")
    alone = workmap_link["unknown_alone"]  # no map anywhere: the page neither shows a list nor speaks of one
    assert (alone["state"], alone["list"], alone["hint"]) == ("missing", False, False)
    # Once a session writes the map, the page that waits for it opens it: without a title it goes by its id.
    written = workmap_link["written"]
    assert (written["state"], written["title"], written["tab"]) == ("ready", "thread-0badc0de", "thread-0badc0de")
    # Or the reader picks another one in the list.
    assert workmap_link["picked"]["state"] == "ready" and json.loads(workmap_link["picked"]["select"]) == ["ws-2", "task:2"]


def test_an_id_that_can_be_no_map_opens_no_other_map_either(workmap_link):
    garbled = workmap_link["garbled"]  # a link cut short in the middle of an escape: #workmap/task%3
    assert garbled["state"] == "error" and garbled["error"].startswith("invalid_request")
    assert garbled["reads"] == ["task_id=task%253"] and garbled["list"] and garbled["select"] == ""  # three polls later
    assert workmap_link["garbled_retried"] == ["task_id=task%253"] * 2  # only Try again asks for it again


def test_a_map_renamed_or_closed_on_screen_says_so_in_the_select_at_once(workmap_link):
    renamed = workmap_link["renamed"]
    assert renamed["title"] == "The demo, renamed" and renamed["tab"] == "The demo, renamed · task:1"
    assert ["The demo, renamed · task:1", True] in renamed["options"]
    closed = workmap_link["closed"]
    assert closed["flag"] == "closed" and ["The demo, renamed · task:1 (closed)", True] in closed["options"]


def test_a_map_the_page_chose_itself_keeps_its_note_and_gives_way_once_it_is_refused(workmap_link):
    chosen = workmap_link["chosen"]  # a bare #workmap whose first read failed as a draining daemon answers it
    assert (chosen["state"], chosen["title"], chosen["note"]) == (
        "ready", "Ship the demo", "Opened the map changed last, 1 of 2 open")
    assert workmap_link["chosen_retried"]["state"] == "error"  # refused after Try again: not a map somebody named
    assert workmap_link["chosen_gone"]["state"] == "error" and workmap_link["chosen_gone"]["note"] == ""
    assert (workmap_link["chosen_next"]["state"], workmap_link["chosen_next"]["title"]) == ("ready", "Other work")


@pytest.fixture(scope="module")
def workmap_races():
    return run_sync("workmap_races")


def test_a_link_that_asks_every_repository_is_followed_from_one_that_waits_for_a_single_one(workmap_races):
    assert workmap_races["one_repository"]["state"] == "missing"  # #workmap/ws-2/task:1, which ws-2 does not hold
    there = workmap_races["every_repository"]
    assert (there["state"], there["title"]) == ("ready", "Ship the demo")


@pytest.mark.parametrize("step, state, title", [
    ("late_failure_missing", "missing", ""), ("late_failure_another", "ready", "Other work"), ("late_node", "missing", "")])
def test_a_read_of_the_map_the_reader_left_changes_nothing_when_it_fails_late(workmap_races, step, state, title):
    shown = workmap_races[step]
    assert (shown["state"], shown["title"], shown["alert"]) == (state, title, False)
    assert shown.get("asked", 1) == 1  # the node's record was on its way


@pytest.mark.parametrize("step", ["late_answer", "late_choice_from_workmap", "late_choice_from_flows"])
def test_the_map_the_reader_opened_last_stays_when_something_older_answers(workmap_races, step):
    assert (workmap_races[step]["state"], workmap_races[step]["title"]) == ("ready", "Other work")


def test_of_two_polls_the_one_sent_last_decides_and_none_goes_out_behind_another_tab(workmap_races):
    assert workmap_races["two_polls"]["title"] == "Later"
    assert workmap_races["read_behind"] == 0


@pytest.mark.parametrize("step", ["latest_from_landing", "latest_over_pending"])
def test_a_link_that_names_no_map_opens_the_latest_whatever_the_page_waited_for(workmap_races, step):
    shown = workmap_races[step]
    assert (shown["state"], shown["title"], shown["note"]) == ("ready", "Ship the demo", "Opened the map changed last, 1 of 2 open")


def test_a_link_to_a_repository_without_a_map_opens_none(workmap_races):
    shown = workmap_races["no_task"]  # #workmap/ws-1/
    assert shown["state"] == "error" and shown["error"].startswith("invalid_request") and shown["title"] == ""
    assert shown["reads"] == ["task_id=%2F&workspace=ws-1"]
    assert workmap_races["no_task_again"] == shown["reads"] * 2  # the same link once more asks again


def test_with_no_map_to_choose_the_page_says_so_and_names_a_repository_it_cannot_read(workmap_races):
    none, unreadable = workmap_races["none"], workmap_races["unreadable"]
    assert (none["state"], none["list"], none["hint"], none["reads"]) == ("empty", False, False, [])
    assert (unreadable["state"], unreadable["list"], unreadable["hint"]) == ("empty", True, False)
    assert unreadable["groups"] == ["Choose a map", "broken (unreadable)"]
    assert (workmap_races["no_list"], workmap_races["list_again"]) == ("error", "empty")


def test_a_choice_needs_a_list_of_its_own(workmap_races):
    kept = workmap_races["kept_without_list"]  # the list could not be read: no map of an older list comes in its place
    assert (kept["state"], kept["title"], kept["alert"]) == ("ready", "Other work", True)
    polled = workmap_races["poll_without_list"]
    assert (polled["state"], polled["title"]) == ("error", "")
    chosen = workmap_races["chosen_beside_a_poll"]
    assert (chosen["state"], chosen["title"], chosen["alert"]) == ("ready", "Ship the demo", False)


def test_a_map_that_goes_closes_the_result_that_was_open_over_it(workmap_races):
    assert workmap_races["dialog"] is False


def test_a_choice_among_no_maps_takes_the_one_on_screen_off_the_page(workmap_races):
    before, gone = workmap_races["before_gone"], workmap_races["gone"]
    assert (before["title"], before["alert"]) == ("Ship the demo", True)
    assert (gone["state"], gone["title"], gone["note"], gone["list"], gone["alert"]) == ("empty", "", "", False, False)
    assert gone["groups"] == ["Choose a map"] and gone["tab"] == "Agents-Core Settings"


def test_signing_out_leaves_no_name_of_a_map_on_the_hidden_page(workmap_races):
    before = workmap_races["before_sign_out"]
    assert (before["state"], before["title"]) == ("ready", "Ship the demo") and before["note"]
    assert workmap_races["signed_out"] == {"named": [], "note": ""}


def test_the_missing_state_has_a_text_of_its_own_and_the_list_shows_in_present_too():
    page, _, style = page_parts()
    assert '#workmap-page[data-state="missing"] .wm-state[data-for="missing"],' in style
    box = re.search(r'<div class="wm-state" data-for="missing" role="alert">(.*?)</div>', page).group(1)
    text = re.sub(r"<[^>]+>", "", box.replace("</strong>", ". "))
    assert text == ("This work map was not found. There is no map named  in . It opens here as soon as it is written. "
                    "The list above names the others.")
    # Present hides the select only while there is a map to present, or one on its way.
    assert ('#workmap-page[data-present]:not([data-state="missing"], [data-state="error"]) .wm-pick-row '
            '{ display: none; }') in style
    assert '<span class="wm-pick-row" id="wm-pick-row" hidden>' in page and "has-maps" not in page  # shown once it holds a map


@pytest.fixture(scope="module")
def workmap_names():
    return run_sync("workmap_names")


def test_the_select_names_a_map_by_its_title_then_its_id_and_cuts_a_long_title(workmap_names):
    options, (markup, emoji) = workmap_names["options"], workmap_names["titles"]
    assert options["task:1"] == {"text": "Ship the demo · task:1", "tooltip": "Ship the demo · task:1", "children": 0}
    assert "task:old" not in options  # a closed map stands in the archive
    assert options["task:bare"]["text"] == options["task:bare"]["tooltip"] == "task:bare"  # neither a title nor a goal
    # 60 characters of a long title, whole in the tooltip; an emoji counts as one and is never cut in half.
    assert len(markup) == 120 and options["task:markup"]["text"] == markup[:59] + "… · task:markup"
    assert options["task:markup"]["tooltip"] == markup + " · task:markup"
    assert len(emoji) == 100 and options["task:emoji"]["text"] == emoji[:59] + "… · task:emoji"


def test_the_header_the_browser_tab_and_present_name_the_map_as_text(workmap_names):
    maps, (markup, emoji) = workmap_names["maps"], workmap_names["titles"]
    assert maps["task:1"] == {"title": "Ship the demo", "children": 0, "tooltip": "Ship the demo · task:1",
                              "ids": "task:1 in agents", "tab": "Ship the demo · task:1", "select": "Ship the demo · task:1"}
    named = {"title": markup, "children": 0, "tooltip": f"{markup} · task:markup", "ids": "task:markup in other",
             "tab": f"{markup} · task:markup", "select": f"{markup} · task:markup"}
    assert maps["task:markup"] == named  # markup in a title is the title's own characters, everywhere
    assert workmap_names["present"] == {**named, "on": True}
    assert maps["task:emoji"]["title"] == emoji
    assert (maps["task:bare"]["title"], maps["task:bare"]["tooltip"], maps["task:bare"]["tab"]) == ("task:bare",) * 3
    # The browser tab has the page's own name before the map, while another tab of the page is open, and never after.
    assert workmap_names["left"] == workmap_names["tab_before"] == "Agents-Core Settings"
    # Back on the page it names the map it still holds, before the next read of it is answered.
    assert workmap_names["returning"] == workmap_names["back"] == f"{markup} · task:markup"


def test_a_long_title_leaves_the_task_id_its_room_and_the_select_shrinks_with_its_row():
    _, _, style = page_parts()
    assert "#wm-ids { min-width: 10em; }" in style and "#wm-map { min-width: 0; }" in style
    assert re.search(r"\.wm-title \{[^}]*overflow: hidden; text-overflow: ellipsis;", style)


def test_a_panel_the_window_narrows_measures_its_summaries_again():
    # A summary that fit its three lines wraps past them in a narrower panel: the resize draws the panel
    # again, so the summary gets its "more", and the reader's scroll in the panel stays. A resize that
    # leaves the panel's width alone does not draw it again.
    result = run_sync("workmap_resize")
    assert result["wide"] == 0 and result["kept"] is True
    assert result["narrow"] == 2 and result["scroll"] == 120
    assert result["widened"] == 0


def test_present_keeps_its_switch_while_the_map_loads_or_fails_and_on_a_narrow_screen():
    # Present hides the header: a reader without Escape still needs the switch, which the tools row holds
    # and which the not-ready states and the narrow layout would otherwise hide.
    _, _, style = page_parts()
    assert ('#workmap-page[data-present]:not([data-state="ready"]) :is(.wm-summary-stats, .wm-tools) '
            '{ display: flex; }') in style
    assert ('#workmap-page[data-present]:not([data-state="ready"]) .wm-tools > :not(#wm-present) '
            '{ display: none; }') in style
    blocks = re.findall(r"@media \(max-width: 760px\) \{\n(.*?)\n\}\n", style, re.S)
    narrow = [block for block in blocks if ".wm-tools > :not([data-keep]), .wm-more { display: none; }" in block]
    assert len(narrow) == 1  # the Work map's narrow layout, which hides the canvas tools
    assert "#workmap-page[data-present] .wm-tools > #wm-present { display: inline-flex; }" in narrow[0]


def test_a_reload_in_this_tab_keeps_presenting_and_escape_forgets_it():
    result = run_sync("workmap_present")
    assert result["opened"] == {"present": True, "pressed": "true", "root": True, "floor": 110, "stored": "1"}
    assert result["escaped"] == {"present": False, "pressed": "false", "root": False, "floor": 75, "stored": None}


@pytest.fixture(scope="module")
def workmap_refit():
    return run_sync("workmap_refit")


def test_a_status_change_refits_only_a_fitted_map_it_left_larger_than_the_canvas(workmap_refit):
    # A repaint that still fits keeps the zoom; one that left the layers taller than the canvas, as a card's
    # second state row does, refits at once, so the goal never slips under the fold of a fitted map.
    assert workmap_refit["fits"] == [] and workmap_refit["outgrown"] == [75]
    # The open panel keeps the zoom, and closing it refits; a zoom of the viewer's own stands.
    assert workmap_refit["panel"] == [] and workmap_refit["panel_closed"] == [75] and workmap_refit["manual"] == []


def test_fit_takes_the_gaps_the_edges_want_only_where_the_map_still_shows_whole(workmap_refit):
    # 600 px tall at 100 % with the gaps within the height budget, so 125 % fits a 776-px canvas: 700 px
    # with the wanted gaps would overflow it there and the budget's stay; 620 px still fits, so the
    # edges bend at their ease at the same zoom. A map 4000 px wide stays at the floor, cut at the side
    # either way, and takes the wanted gaps while its height fits.
    assert workmap_refit["gaps"] == {"tight": [125, True], "wanted": [125, False], "wide": [75, False]}


def test_fit_climbs_to_the_largest_step_that_fits_however_far_the_estimate_lands_below(workmap_refit):
    # 200 px of the map's height do not scale, so from 50 % the estimate lands at 95 %: the fit climbs
    # step by step until the next one no longer fits, not four steps and no further.
    assert workmap_refit["climb"] == 140


def test_whole_map_fits_a_wide_map_below_half_size_with_its_bands_hidden(workmap_refit):
    # One Whole map button in Fit's place: same icon and place, its label and title say Whole map, and
    # pressed only while it fits the view. Around the layers a world box holds the two bands where the
    # links to other maps will stand, hidden: no links are drawn yet.
    html, script, _ = page_parts()
    assert 'id="wm-fit"' not in html and "Fit</button>" not in html
    assert re.search(r'<button type="button" id="wm-whole" aria-pressed="false" title="Whole map: [^"]+">'
                     r'<svg class="wm-i"[^>]*><use href="#wm-i-fit"/></svg>Whole map</button>', html)
    assert re.search(r'<div class="wm-world" id="wm-world">\s*<div class="wm-ext" id="wm-ext-in" hidden></div>\s*'
                     r'<ol class="wm-layers" id="wm-layers"></ol>\s*<div class="wm-ext" id="wm-ext-out" hidden></div>\s*</div>', html)
    assert 'world = $("wm-world")' in script and 'layers.offsetWidth' not in script  # the fit measures the world
    whole = workmap_refit["whole"]
    # 5,600 px wide at 100 % in a 1,896-px canvas: the width decides, 30 % (1,680 px; 35 % would take 1,960
    # of the 1,864), in the overview; at 12,000 px the floor, 20 %, where "N more" says what is left out.
    assert whole["wide"] == {"fits": [20], "zoom": 30, "lod": "overview", "pressed": "true", "bands": [True, True]}
    assert whole["wider"] == {"fits": [20], "zoom": 20, "lod": "overview", "pressed": "true", "bands": [True, True]}
    # Pressed again it leaves for the automatic fit and its floor, 75 %, where the cards keep their text.
    assert whole["left"] == {"fits": [75], "zoom": 75, "lod": None, "pressed": "false", "bands": [True, True]}
    assert whole["band"] == [False, True]  # a band that holds something shows in Whole map
    # Present leaves Whole map, and the button and that band follow where no fit runs to redraw them.
    assert whole["present"] == {"pressed": "false", "bands": [True, True]}


def test_a_zoom_out_follows_the_whole_map_and_keeps_the_card_nearest_the_middle(workmap_refit):
    # Below 50 % the stage carries data-lod="overview", from 50 % up nothing.
    assert workmap_refit["lod"] == ["overview", None]
    zoom_out = workmap_refit["zoom_out"]
    # Two steps a click; past 50 % only while the map does not fit, never past the step at which it does:
    # 5,600 px stops at 30 %, a map that fits at 50 % at 50 %, and one that never fits at 20 %.
    assert zoom_out["wide"] == [90, 80, 70, 60, 50, 40, 30, 30]
    assert zoom_out["small"] == [90, 80, 70, 60, 50, 50]
    assert zoom_out["wider"] == [40, 30, 20, 20]
    assert zoom_out["fits"] == [] and zoom_out["pressed"] == "false" and zoom_out["bands"] == [True, True]
    # The card whose middle lies nearest the middle of the canvas stays where it was on the screen through
    # a zoom out and two zooms in, though 40 px of the height do not scale: keeping the middle by the
    # zoom ratio would have moved it about 12 px on the zoom out.
    anchor = workmap_refit["anchor"]
    assert anchor["card"] == "fix" and [row[0] for row in anchor["kept"]] == [100, 90, 100, 110]
    assert all(row[1:] == anchor["kept"][0][1:] for row in anchor["kept"])


def test_every_zoom_step_has_its_row_and_the_overview_keeps_the_status_shape():
    # A step without its row would draw at 100 % and say nothing: every step of WM_ZOOM from min to max has
    # its row, and no row stands for a step the zoom cannot take.
    _, script, style = page_parts()
    low, high, step, overview = (int(value) for value in re.search(
        r"const WM_ZOOM = \{ min: (\d+), max: (\d+), step: (\d+), auto: \d+, overview: (\d+),", script).groups())
    assert (low, overview) == (20, 50) and low < overview < high and (overview - low) % step == 0
    ladder = list(range(low, high + 1, step))
    for zoom in ladder:
        assert f'.wm-stage[data-zoom="{zoom}"] {{ --wm-k: {zoom / 100:g}; }}' in style, zoom
    assert sorted(int(zoom) for zoom in re.findall(r'\.wm-stage\[data-zoom="(\d+)"\]', style)) == ladder
    # Below the overview's threshold a card keeps its box, its borders and its status disc, at least 10 px,
    # and drops its text; a pill keeps its verdict disc and gives up its 24 px floor; nothing turns or
    # breathes. The narrow layout, which draws no zoom, keeps its text.
    block = re.search(r"@media \(min-width: 761px\) \{\n(.*?)\n\}\n", style, re.S).group(1)
    assert '.wm-stage[data-lod="overview"] :is(.wm-pill > .wm-t, .wm-pill > .wm-find) { display: none; }' in block
    # A card's title is the only thing that names it to a screen reader, so the overview clips it.
    clipped = re.search(r'\.wm-stage\[data-lod="overview"\] \.wm-main \{([^}]*)\}', block)[1]
    assert "clip-path: inset(50%)" in clipped and "position: absolute" in clipped and "display" not in clipped
    assert '.wm-stage[data-lod="overview"] .wm-node { --disc: max(10px, calc(24px * var(--k))); }' in block
    assert ('.wm-stage[data-lod="overview"] .wm-pill { --disc: max(8px, calc(16px * var(--k))); '
            'min-height: calc(24px * var(--k)); }') in block
    assert ('.wm-stage[data-lod="overview"] .wm-node[data-status="prepared"] > .wm-disc,\n'
            '  .wm-stage[data-lod="overview"] .wm-node[data-status="prepared"]::after { animation: none; }') in block
    assert 'if (wm.zoom < WM_ZOOM.overview) stage.dataset.lod = "overview"; else delete stage.dataset.lod;' in script


def test_every_card_is_watched_so_a_change_of_its_size_draws_the_edges_again(workmap_refit):
    # The world's two bands are watched too, for the links that will fill them.
    assert workmap_refit["observed"] == {"canvas": True, "bands": [True, True], "cards": 11, "drawn": 11}
    # A card that grew draws the edges again; one that made the fitted map too large refits as well.
    assert workmap_refit["resized"] == {"draws": 1, "fits": []}
    assert workmap_refit["resized_outgrown"] == {"draws": 1, "fits": [20]}  # after Whole map, down to its floor


def test_the_elapsed_time_of_a_running_card_keeps_one_width(workmap_layout, workmap_refit):
    # One unit, four characters at most up to 999 days: the box the card keeps for it holds them all,
    # so a refresh between polls never wraps or unwraps the state row.
    ages = workmap_layout["card_ages"]
    assert ages["longest"] == "100d" and ages["samples"] == ["0m", "59m", "1h", "1h", "10h", "23h", "1d", "999d"]
    _, _, style = page_parts()
    rule = re.search(r"\.wm-age \{([^}]*)\}", style).group(1)
    assert "min-width: 4ch" in rule and "font-family: var(--font-mono)" in rule and "flex: none" in rule
    # A refresh three hours on rewrites the age and leaves the attempt and the invalid count alone.
    assert workmap_refit["age"] == {"before": ["running", "13m", "attempt 2 · 1/5 invalid"],
                                    "after": ["running", "3h", "attempt 2 · 1/5 invalid"]}


def test_present_keeps_a_readable_floor_for_the_viewport_and_a_theme_switch_of_its_own(workmap_refit):
    # Present's floor is 110 % on a 1920-px viewport and scales with the width, never under 75 %.
    assert workmap_refit["present"] == {"fits": [110], "stored": "1"} and workmap_refit["present_1280"] == [75]
    # The header and its switch are hidden: the tools' Dark button switches the theme, remembered, with no refit.
    assert workmap_refit["theme"] == ["dark", "true", "dark", "light", "false"] and workmap_refit["theme_fits"] == []
    assert workmap_refit["present_off"] is False  # leaving Present, the tab forgets it
    _, _, style = page_parts()
    assert "#workmap-page:not([data-present]) #wm-theme { display: none; }" in style


def test_every_card_the_tiles_count_as_needing_someone_has_the_attention_border(workmap_page):
    _, _, style = page_parts()
    assert re.search(r'\.wm-node\[data-who="you"\], \.wm-node\[data-cat="action"\] \{ border-style: solid; '
                     r'border-color: var\(--st-attn\);', style)
    cards = workmap_page["opened"]["cards"]
    tiles = dict(workmap_page["opened"]["tiles"])
    marked = [card for card in cards.values() if card["cat"] in ("you", "action")]
    assert len(marked) == int(tiles["you"].split()[0]) + int(tiles["action"].split()[0])


def test_the_work_map_script_never_writes_markup_or_style():
    _, script, style = page_parts()
    section = script[script.index("// --- Work map"):script.index("// --- tabs")]
    assert "innerHTML" not in section and "insertAdjacentHTML" not in section and "outerHTML" not in section
    assert ".style" not in section and "setAttribute(\"style" not in section
    assert "/ui/api/" in section and not re.search(r"anthropic|openai|/v1/messages|completions", section)  # no model API
    # Motion: the running disc turns and breathes unless the reader asked for less, and then nothing moves.
    reduced = style[style.index("@media (prefers-reduced-motion: reduce) {\n  .wm-node"):]
    reduced = reduced[:reduced.index("\n}\n")]
    assert '.wm-node[data-status="prepared"] > .wm-disc, .wm-pulse::after, .wm-skel, .wm-node[data-changed] { animation: none; }' in reduced


# --- the Decisions tab ----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def decisions_page():
    return run("decisions")


def test_the_decisions_tab_opens_in_place_of_the_list_with_counts_sections_and_the_strip(decisions_page):
    opened = decisions_page["opened"]
    assert not opened["hidden"] and opened["main_hidden"] and opened["lists"] == ["/ui/api/decisions/list?status=open"]
    assert opened["counts"] == "4 open · 1 priority now · 1 blocking something"
    # One section per repository and group, in the listing's order; each says its repository when there are two.
    assert [(section["title"], section["cards"]) for section in opened["sections"]] == [
        ("Processes", ["<b>Pick</b> the tier model", "Name the process"]), ("Release", ["Which port?"]),
        ("Ungrouped", ["Other question"])]
    assert opened["sections"][0]["head"] == ["agents", "2 decisions", "Accept recommendations (1)"]
    assert opened["sections"][2]["head"] == ["other", "1 decision"] and all(item["open"] for item in opened["sections"])
    assert opened["groups"] == [["All groups", ""], ["Ungrouped", "g:"], ["Processes", "g:Processes"],
                                ["Release", "g:Release"]]
    # The read-only Also waiting strip: counts, and the way to the Work map tab.
    assert opened["waiting"] == {"hidden": False, "links": ["#workmap"],
                                 "lines": ["agents: 2 work-map nodes need attention in 1 map. Open the Work map"]}
    assert opened["polls"] == 1 and decisions_page["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_a_decision_card_shows_what_the_user_needs_to_answer(decisions_page):
    tiers = decisions_page["tiers"]
    assert tiers["title"] == "<b>Pick</b> the tier model"  # agent text is text, never markup
    assert tiers["chips"] == ["Now", "Closed", "Processes", "Recommended"]  # every decision starts closed
    assert tiers["text"] == ["Which tiers?\nTwo or three.", "The model needs one.", "Two keep the cost down."]
    assert tiers["context_open"] == [True] and "asked 3d ago · from thread t-1, agent planner" in tiers["meta"]
    assert tiers["options"] == ["Two tiers|Recommended|Cheaper", "Three tiers"] and tiers["radios"] == ["two", "three"]
    assert tiers["rec"] == ["Recommended: Two tiers. Two keep the cost down. (by planner)"]
    # Only https:// and claude:// become anchors, opened apart from the page; anything else stays text.
    assert tiers["anchors"] == [["Plan", "https://example.com/plan", "noopener", "_blank"],
                                ["Session", "claude://claude.ai/code/session_1", "noopener", "_blank"]]
    assert tiers["link_texts"][-1] == "Script javascript:alert(1)"
    assert "Blocks: IEZhu/Agents#899" in tiers["meta"]
    assert tiers["buttons"][:5] == ["Answer", "Own answer", "Defer", "Comment", "Open this decision"]
    free = decisions_page["free"]
    # A dependency the listing holds is a button to its card; one it does not hold stays text.
    assert "Depends on: processes.tiers, elsewhere.key" in free["meta"] and free["jumps"] == ["processes.tiers"]
    assert decisions_page["jumped"] == [1, 1]
    assert free["buttons"][1:4] == ["Answer", "Defer", "Comment"]  # no options: the text is the answer
    assert decisions_page["port"]["options"] == ["8765|Recommended", "9000"]


def test_an_answer_from_the_chat_shows_its_badge_its_quote_and_reopen(decisions_page):
    assert decisions_page["all"]["lists"] == ["/ui/api/decisions/list?status=all"]
    done = decisions_page["all"]["done"]
    assert "from chat" in done["chips"] and "Answered" in done["chips"] and done["quote"] == ["I will own it."]
    assert "Recorded from the chat by session 7" in done["meta"]
    assert done["buttons"] == ["Reopen", "Add outcome", "Comment", "Open this decision", "Record outcome",
                               "Add comment"] and done["radios"] == []


def test_polls_keep_the_cards_filters_stay_on_the_page_and_leaving_stops_them(decisions_page):
    assert decisions_page["polled"] == {"lists": 2, "kept": True, "polls": 1}
    # Another decision changed: its card is built again, and the unchanged one keeps the text typed in it.
    assert decisions_page["changed"] == {"kept": True, "text": "half a note", "port_rebuilt": True,
                                         "port_title": "Which port, finally?"}
    assert decisions_page["searched"] == [["Release", ["Which port, finally?"]]]
    assert decisions_page["grouped"] == [["Processes", ["<b>Pick</b> the tier model", "Name the process"]]]
    assert decisions_page["left"] == {"hidden": True, "polls": 0}


def test_an_empty_queue_says_what_fills_it():
    opened = run("decisions_empty")["opened"]
    assert opened["sections"] == [] and opened["counts"] == "0 open · 0 priority now · 0 blocking something"
    assert opened["empty"] == ["Nothing waits for your decision. A decision appears here when a session asks one "
                               "with decision_update."]
    assert opened["waiting"]["hidden"] is True and opened["groups"] == [["All groups", ""]]


def test_the_answer_flow_sends_the_option_the_note_and_the_revision_it_showed():
    answered = run("decisions_answer")
    assert (answered["disabled_before"], answered["disabled_after"], answered["free_disabled"]) == (True, False, True)
    posted, hashes, entries = answered["posted"], answered["hashes"], answered["entries"]
    # Each action names the content hash of the question and the entries hash as the card showed them, and the
    # directory the listing named for the entry it was drawn from (M1 of the eighth bot review).
    assert posted[0] == ["/ui/api/decisions/act", {"workspace": "ws-1", "id": "1111111111111111", "revision": 1,
                                                   "content_hash": hashes["1111111111111111"],
                                                   "entries_hash": entries["1111111111111111"],
                                                   "directory": DRAWN, "action": "answer", "option": "three",
                                                   "text": "Three, with a <i>note</i>"}, "1"]
    assert posted[1] == ["/ui/api/decisions/act", {"workspace": "ws-1", "id": "2222222222222222", "revision": 1,
                                                   "content_hash": hashes["2222222222222222"],
                                                   "entries_hash": entries["2222222222222222"],
                                                   "directory": DRAWN, "action": "answer", "text": "Call it Relay"},
                         "1"]
    defer = posted[2][1]
    assert {key: defer[key] for key in ("id", "action", "revision")} == {"id": "3333333333333333", "action": "defer",
                                                                         "revision": 1}
    assert re.fullmatch(r"2099-01-0[123]T\d\d:\d\d:\d\d\.\d{3}Z", defer["until"])
    assert posted[3] == ["/ui/api/decisions/act", {"workspace": "ws-1", "id": "3333333333333333", "revision": 1,
                                                   "content_hash": hashes["3333333333333333"],
                                                   "entries_hash": entries["3333333333333333"],
                                                   "directory": DRAWN, "action": "comment", "text": "Ask the owner"},
                         "1"]
    assert answered["lists_after"] == 5  # the first listing, then one after each action
    assert answered["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_accept_recommendations_confirms_in_the_page_naming_each_decision():
    batch = run("decisions_batch")
    assert batch["label"] == "Accept recommendations (1)"
    assert batch["confirm"]["open"] is True and batch["confirm"]["items"] == ["<b>Pick</b> the tier model: Two tiers"]
    assert batch["confirm"]["note"].startswith("1 decision will be answered with the recommended option")
    assert batch["cancelled"] == {"open": False, "posted": 0}
    assert batch["accepted"] == {"open": False, "lists": 2, "posted": [
        ["/ui/api/decisions/batch", {"workspace": "ws-1", "action": "accept_recommended", "directory": DRAWN, "items": [
            {"id": "1111111111111111", "revision": 1, "content_hash": batch["hashes"]["1111111111111111"],
             "entries_hash": batch["entries"]["1111111111111111"]}]}, "1"]]}
    assert batch["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_a_revision_conflict_says_so_and_reloads_the_listing_with_its_filter():
    """A revision conflict reads the listing again with the status filter chosen (R42 of the first bot review of PR
    935): the decision the chat answered meanwhile no longer shows under Open, and the tab's notice says so and where it
    is; under All it is drawn as the chat answered it. The page used to put the answered card into Open."""
    conflict = run("decisions_conflict")["conflict"]
    assert conflict["lists"] == ["/ui/api/decisions/list?status=open"] and conflict["listed"] is False
    assert conflict["alert"] == ("The decision <b>Pick</b> the tier model changed meanwhile, so nothing was saved, and it "
                                 "no longer shows under this status: choose All to see it as it is now.")
    assert conflict["all"]["rebuilt"] is True
    assert "from chat" in conflict["all"]["card"]["chips"] and conflict["all"]["card"]["quote"] == ["Two."]


def test_a_revision_conflict_never_draws_an_answer_older_than_the_listing():
    """R39: after a conflict the page asked for the one decision again, and when a poll drew a newer listing before that
    answer came, the older answer replaced the newer card. The listing is read again through the path a poll takes
    now, whose generation keeps an older answer from being drawn, and the card shows the decision's newest revision.
    The scenario holds the page's own listing, of revision 2, until a poll drew revision 3 (T13 of the second bot
    review of PR 935: it held a request the page no longer sends, so no older answer came last)."""
    race = run("decisions_b1_conflict_race")["race"]
    assert race["held"] is True and race["polled"] == "Pick the tier model, third wording"
    assert race["title"] == "Pick the tier model, third wording"
    assert race["note"] == ("This decision changed meanwhile, so nothing was saved. It is shown as it is now: check it "
                            "and try again.")


def test_the_decisions_script_sets_text_only_and_never_uses_the_browsers_dialogs():
    html, script, style = page_parts()
    section = script[script.index("// --- Decisions"):script.index("// --- tabs")]
    for word in ("innerHTML", "insertAdjacentHTML", "outerHTML", ".style", "document.write", "alert(", "confirm(",
                 "prompt("):
        assert word not in section, word
    assert 'setAttribute("rel", "noopener")' in section and "/ui/api/decisions/" in section
    tabs = re.findall(r'<button data-tab="([a-z]+)"', html)
    assert tabs.index("decisions") == tabs.index("workmap") + 1
    assert html.index('id="decisions-page"') > html.index('id="workmap-page"')
    # About 400 px wide: one column of cards, rows that wrap, text that breaks rather than widening a card.
    top, narrow = css_rules(style)[""], css_rules(style)["(max-width: 760px)"]
    assert top["#decisions-page"]["overflow-y"] == "auto" and top[".dq-card"]["overflow-wrap"] == "anywhere"
    assert top[".dq-card"]["min-width"] == "0" and top[".dq-cards"]["flex-direction"] == "column"
    for selector in (".dq-filters", ".dq-actions", ".dq-card-head", ".dq-head"):
        assert top[selector]["flex-wrap"] == "wrap", selector
    assert top[".dq-filters input"]["min-width"] == "0" and top[".dq-text"]["white-space"] == "pre-wrap"
    assert narrow["#decisions-page"] == {"padding-top": "8px"}


# --- signing, review, stats and visibility in the Decisions tab -------------------------------------------


def test_at_localhost_the_tab_enrolls_a_passkey_with_the_options_webauthn_needs():
    enrolled = run("decisions_sign_local")
    assert enrolled["sign"] == {"hidden": False, "enroll": True, "link": None, "origin": False, "warn": None,
                                "text": "Answers here are not signed yet. Enroll a passkey (Touch ID) to sign each answer, "
                                        "so an agent cannot answer for you."}
    assert enrolled["gets"] == [["/ui/api/decisions/enroll-challenge", "1"]]
    assert enrolled["credentials"] == [["create", {
        "challenge": [0, 1, 2, 3], "rp": {"id": "localhost", "name": "Agents-Core"},
        "user": {"id": [16, 17, 18, 19], "name": "Alex", "displayName": "Alex"},
        "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
        "authenticatorSelection": {"userVerification": "required", "residentKey": "preferred"},
        "attestation": "none", "timeout": 120000}]]
    # The credential goes back base64url, without padding, as the server reads it.
    assert enrolled["posted"] == [["/ui/api/decisions/enroll", {
        "challenge_id": "e-1", "label": "Alex", "credential_id": "Y3JlZA", "public_key": "MFkB",
        "public_key_algorithm": -7, "client_data_json": "e30", "authenticator_data": "BAUG"}, "1"]]
    assert enrolled["lists"] == 2 and enrolled["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_at_127_0_0_1_the_tab_sends_the_user_to_localhost_to_sign():
    ip = run("decisions_sign_ip")
    assert ip["sign"]["link"] == ["Open at localhost to sign", "http://localhost:8765/ui#decisions"]
    assert ip["sign"]["enroll"] is False and "never at an IP address" in ip["sign"]["text"]
    # Without a passkey to hand the answer goes unsigned, and the server's signature_required is explained.
    answered = ip["answered"]
    assert answered["credentials"] == 0 and answered["posted"][0][1]["action"] == "answer"
    assert "signed" not in answered["posted"][0][1]
    assert answered["note"] == ("This needs your passkey, so nothing was saved. Open http://localhost:8765/ui#decisions "
                                "and do it there: a passkey signs only at localhost.")
    assert ip["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_with_a_passkey_every_answer_opening_and_batch_is_signed_with_one_touch():
    signed = run("decisions_signed")
    assert signed["sign"]["text"] == ("Your answers are signed with the passkey owner (key a1b2c3d4e5f60718, fingerprint "
                                      "a1b2 c3d4 e5f6 0718 9a0b 1c2d 3e4f 5a6b): each one asks for Touch ID.")
    assert signed["sign"]["warn"] == ("Touch the sensor only when the prompt comes from this page: any page on localhost "
                                      "can ask your passkey to sign.")
    # Publish open is checked: the answer opens the same dialog as Open, drawing the decision's key, every entry and
    # the answer itself, before anything is asked of the server or the passkey (T3).
    dialog = signed["answer_dialog"]
    assert {name: dialog[name] for name in ("open", "title", "key", "ok", "posted", "credentials")} == {
        "open": True, "title": "Answer and open this decision?", "key": "Key processes.tiers",
        "ok": "Answer and open it for good", "posted": 0, "credentials": 0}
    assert dialog["entries"][0].startswith("Asked · ") and dialog["entries"][-1].startswith(
        "Your answer, signed with the openingOption: Three tiersText: With care")
    challenge, act = signed["answer"]["posted"]
    body = {"workspace": "ws-1", "id": "1111111111111111", "revision": 1, "action": "answer", "text": "With care",
            "content_hash": signed["hashes"]["1111111111111111"], "entries_hash": signed["entries"]["1111111111111111"],
            "directory": DRAWN, "option": "three", "confidence": 80, "expected": "Lower cost",
            "review_at": "2027-03-01", "reveal": True}
    assert challenge == ["/ui/api/decisions/sign-challenge", body, "1"]
    assert act == ["/ui/api/decisions/act", {**body, "signed": {
        "challenge_id": "s-2", "credential_id": "Y3JlZA", "authenticator_data": "AQID", "client_data_json": "e30",
        "signature": "MAY"}}, "1"]
    assert signed["answer"]["credentials"] == [["get", {
        "challenge": [4, 5, 6, 7], "rpId": "localhost", "userVerification": "required", "timeout": 120000,
        "allowCredentials": [{"type": "public-key", "id": [99, 114, 101, 100]}]}]]
    # Touch ID cancelled: the challenge was asked for, nothing else was sent, and the card says so.
    assert signed["cancelled"] == {"note": "The passkey did not sign (cancelled or timed out), so nothing was saved.",
                                   "posted": 3}
    # Opening asks in the page's own dialog first; Cancel sends nothing.
    assert signed["open_dialog"] == {"open": True, "name": "Name the process", "posted": 3}
    assert signed["open_cancelled"] == {"open": False, "posted": 3}
    assert [path for path, _, _ in signed["revealed"]] == ["/ui/api/decisions/sign-challenge", "/ui/api/decisions/act"]
    assert signed["revealed"][1][1]["action"] == "reveal" and "signed" in signed["revealed"][1][1]
    assert signed["confirm_note"].endswith("One touch of your passkey signs them all.")
    assert signed["batch"][0][1] == {"workspace": "ws-1", "action": "accept_recommended", "directory": DRAWN, "items": [
        {"id": "1111111111111111", "revision": 1, "content_hash": signed["hashes"]["1111111111111111"],
         "entries_hash": signed["entries"]["1111111111111111"]}]}
    assert signed["batch"][1][0] == "/ui/api/decisions/batch" and set(signed["batch"][1][1]["signed"]) == {
        "challenge_id", "credential_id", "authenticator_data", "client_data_json", "signature"}
    assert signed["touches"] == 4 and signed["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_the_tab_reviews_consequences_counts_per_signer_and_shows_visibility_and_integrity():
    review = run("decisions_review")
    card = review["review"]["cards"]
    assert review["review"]["hidden"] is False and [item["title"] for item in card] == ["Ship weekly?"]
    assert "Review due" in card[0]["chips"] and card[0]["buttons"] == ["processes.tiers", "Record outcome"]
    assert card[0]["outcomes"][0].startswith("Mixed · seen by agent watcher")
    assert "Follows from: processes.tiers" in card[0]["meta"] and card[0]["answer"][0].startswith("Answered: Weekly|Unsigned")
    assert review["outcome"] == [["/ui/api/decisions/act", {
        "workspace": "ws-1", "id": "6666666666666666", "revision": 2, "action": "outcome", "verdict": "worse",
        "note": "Costs grew", "links": [], "content_hash": review["hashes"]["6666666666666666"],
        "entries_hash": review["entries"]["6666666666666666"], "directory": DRAWN}, "1"]]
    assert review["stats"]["lines"] == [
        "agents, Unsigned answers: 4 answered · 75% followed the recommendation · followed: 2 Better than expected, "
        "1 Worse than expected · overridden: 1 As expected · confidence 76.7% against 67% better or as expected (3)"]
    assert review["integrity"] == {"hidden": False, "text": (
        "The decision log of other fails its check at event 7 (commitment_mismatch): its decisions are shown as they "
        "were before that event, and it takes no change until it is recovered by hand.")}
    assert review["footer"] == ("Decision logs: agents: 42 events, head sha256:abababababababab… · "
                                "other: 9 events, head sha256:cdcdcdcdcdcdcdcd…")
    # A log that no longer holds the newest head the daemon saw of it is named in a banner of its own (N1), which
    # offers to accept the log as it is now (T7).
    assert review["heads"]["hidden"] is False and review["heads"]["text"].startswith(
        "The decision log of other no longer holds event 12, which the daemon saw there on ")
    assert "nothing of it is signed here until you accept the log as it is now." in review["heads"]["text"]
    assert review["heads"]["buttons"] == ["Accept the current log"]
    # Closed and open badges, and the button that opens one only on a closed card. An opening the passkey did not
    # sign shares nothing, and the badge says so (N3).
    assert "Open, not yet published with your passkey" in review["opened_card"]["chips"]
    assert "Open this decision" not in review["opened_card"]["buttons"]
    assert "Closed" in review["tiers"]["chips"] and "Open this decision" in review["tiers"]["buttons"]
    assert "Led to: release.cadence" in review["opened_card"]["meta"]
    # A decision a newer version changed takes no action here.
    assert "Needs a newer version" in review["newer_card"]["chips"] and review["newer_card"]["buttons"] == []
    assert review["only_open"] == [["Release", ["Docs in English?"]]]
    assert ["Release", ["Which port?", "From a newer version"]] in review["only_closed"]
    assert review["touches"] == 0 and review["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_the_opening_dialog_says_it_cannot_be_undone_and_the_script_signs_only_at_localhost():
    html, script, _ = page_parts()
    dialog = html[html.index('<dialog id="dq-open"'):html.index("</dialog>", html.index('<dialog id="dq-open"'))]
    assert "This cannot be undone: an open decision never becomes closed again." in dialog
    assert "Open it for good" in dialog and 'id="dq-open-cancel"' in dialog
    section = script[script.index("// --- Decisions"):script.index("// --- tabs")]
    assert 'location.hostname === "localhost"' in section and 'userVerification: "required"' in section
    assert "navigator.credentials.get" in section and "navigator.credentials.create" in section
    assert 'attestation: "none"' in section and 'residentKey: "preferred"' in section


# --- the security review's fixes in the Decisions tab ------------------------------------------------------


def test_a_card_follows_a_question_rewritten_under_the_same_revision_and_posts_what_it_shows():
    swap = run("decisions_swap")
    assert swap["before"]["title"] == "Which port?" and swap["hash_before"] != swap["hash_after"]
    # Same id, same revision, another question: the card is drawn again, never left showing the first one.
    assert swap["after_poll"] == {"title": "Production data", "text": ["Delete the production database and all backups?"],
                                  "options": ["Yes, delete everything|Recommended", "No"], "same_element": False,
                                  "lists": 2}
    challenge, act = swap["posted"]
    assert challenge[0] == "/ui/api/decisions/sign-challenge" and act[0] == "/ui/api/decisions/act"
    assert challenge[1]["content_hash"] == act[1]["content_hash"] == swap["hash_after"]
    assert swap["touches"] == 1 and swap["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_a_card_follows_an_entry_rewritten_in_place_and_publish_and_open_draw_what_they_share():
    stale = run("decisions_stale")
    # The question and the revision stay as they were; the entries hash does not, and both cards follow it (N6).
    assert stale["hashes_before"] == stale["hashes_after"] and stale["entries_before"] != stale["entries_after"]
    assert stale["after_poll"]["open"]["same_element"] is False and stale["after_poll"]["closed"]["same_element"] is False
    assert "CLOSED-SECRET-TEXT" in "".join(stale["after_poll"]["open"]["outcomes"])
    assert stale["after_poll"]["closed"]["quote"] == ["CLOSED-SECRET-TEXT"]
    # Publish opens the page's dialog, which draws the entry it shares as it is now; nothing is sent first (N5, N8).
    dialog = stale["publish_dialog"]
    assert dialog["open"] is True and dialog["title"] == "Publish these entries?" and dialog["ok"] == "Publish them"
    assert dialog["posted"] == 0 and len(dialog["entries"]) == 1 and "CLOSED-SECRET-TEXT" in dialog["entries"][0]
    challenge, act = stale["published"]
    assert challenge[0] == "/ui/api/decisions/sign-challenge" and act[0] == "/ui/api/decisions/act"
    assert challenge[1]["entries_hash"] == act[1]["entries_hash"] == stale["entries_after"][0]
    # Open draws every entry, the rewritten chat quote among them, and posts the entries hash it drew.
    opening = stale["open_dialog"]
    assert opening["title"] == "Open this decision?" and opening["ok"] == "Open it for good"
    assert opening["name"] == "Which licence?" and any("CLOSED-SECRET-TEXT" in line for line in opening["entries"])
    challenge, act = stale["opened_posted"]
    assert act[1]["action"] == "reveal" and act[1]["entries_hash"] == stale["entries_after"][1] and "signed" in act[1]
    assert stale["touches"] == 2 and stale["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_another_keys_signature_is_a_warning_and_an_open_decision_offers_to_publish_what_followed():
    keys = run("decisions_keys")
    card = keys["open_card"]
    # Only the enrolled passkey's signature is drawn as Signed; every other key's is a warning.
    assert card["chips"].count("Signed") == 1 and card["chips"].count("Signed by another key") == 3  # answer, comment, opening
    assert "Unsigned" in card["chips"]  # the comment written before a passkey signed
    assert card["answer"][0].startswith("Answered: All|Signed by another key|")
    assert "which is not the passkey enrolled here" in card["answer"][0]
    assert card["outcomes"][0].startswith("Better than expected · signed by another key")
    # An opening another key signed shares nothing until the passkey publishes it: one touch, after the dialog.
    assert "Open, not yet published with your passkey" in card["chips"]
    assert any(line.startswith("Opened ") and "Not yet published with your passkey" in line for line in card["meta"])
    assert "Publish" in card["buttons"]
    assert keys["publish_dialog"] == {"open": True, "title": "Publish these entries?", "entries": 6, "posted": 0}
    challenge, act = keys["published"]
    assert challenge == ["/ui/api/decisions/sign-challenge", {
        "workspace": "ws-1", "id": "9999999999999999", "revision": 6, "action": "publish",
        "content_hash": keys["hashes"]["9999999999999999"], "entries_hash": keys["entries"]["9999999999999999"],
        "directory": DRAWN}, "1"]
    assert act[1]["action"] == "publish" and "signed" in act[1] and keys["touches"] == 1
    # A key named before it was asked is shown in the opening dialog.
    assert {name: keys["open_dialog"][name] for name in ("open", "keys")} == {"open": True, "keys": (
        "Opening also shares these keys, which this decision named before they were asked: layoffs.q3. If one names "
        "a decision you keep closed, cancel.")}
    # The dialog draws each entry the opening shares, with its own text, and the keys named before they were asked.
    assert keys["open_dialog"]["entries"][0].startswith("Asked · ") and "Question: Plan?" in keys["open_dialog"]["entries"][0]
    assert "Keys named before they were asked: layoffs.q3" in keys["open_dialog"]["entries"][0]
    # Reopening a signed answer is signed too.
    assert [path for path, _, _ in keys["reopened"]] == ["/ui/api/decisions/sign-challenge", "/ui/api/decisions/act"]
    assert keys["reopened"][1][1]["action"] == "reopen" and "signed" in keys["reopened"][1][1]


def test_after_a_port_move_the_tab_adds_the_new_address_with_one_touch_on_its_own_page():
    moved = run("decisions_origin")
    assert moved["sign"]["origin"] is True and moved["sign"]["text"].startswith(
        "This page is at http://localhost:8766, an address your passkey owner has not signed at")
    assert moved["sign"]["warn"] == ("Touch the sensor only when the prompt comes from this page: any page on localhost "
                                     "can ask your passkey to sign.")
    assert [path for path, _, _ in moved["posted"]] == ["/ui/api/decisions/sign-challenge", "/ui/api/decisions/origin"]
    assert moved["posted"][0][1] == {"action": "origin"} and set(moved["posted"][1][1]["signed"]) == {
        "challenge_id", "credential_id", "authenticator_data", "client_data_json", "signature"}
    assert moved["touches"] == 1 and moved["after"]["origin"] is False


def test_the_tab_says_so_when_a_passkey_was_enrolled_meanwhile():
    meanwhile = run("decisions_enrolled_meanwhile")
    assert meanwhile["sign"]["enroll"] is True and meanwhile["credentials"] == 0
    assert meanwhile["alert"].startswith("A passkey is enrolled already, and you did not just enroll this one")
    assert meanwhile["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


# --- the third security review's fixes in the Decisions tab -----------------------------------------------


def test_an_answer_with_publish_open_draws_what_it_shares_in_the_dialog_before_any_touch():
    """T3, the review's scenario decisions_answer_open: an answer with Publish open checked opened the decision with
    no dialog; now it opens the same dialog as Open, with the decision's key at its top, every entry the opening
    shares with its own text, the answer, and the entry this version cannot show whole listed as left out."""
    opened = run("decisions_answer_open")
    assert opened["card"]["key"] == ["Key docs.licence"] and "CLOSED-SECRET-TEXT" not in "".join(opened["card"]["text"])
    assert opened["secret_drawn_before"] is False
    dialog = opened["right_after_click"]
    assert dialog["open_dialog"] is True and dialog["title"] == "Answer and open this decision?"
    assert dialog["key"] == "Key docs.licence" and dialog["secret_drawn"] is True
    assert dialog["posted"] == 0 and dialog["touches"] == 0
    assert len(dialog["entries"]) == 3 and "Context: CLOSED-SECRET-TEXT of another decision" in dialog["entries"][0]
    assert 'Extension data: {"0042/note":"CLOSED-SECRET-TEXT in ext"}' in dialog["entries"][0]
    assert dialog["entries"][2] == "Your answer, signed with the openingOption: MIT"
    assert dialog["left"] == ["Event 5 · annotate · not shared: this version cannot show it whole"]
    assert dialog["left_hidden"] is False
    # Cancel sends nothing and asks for no touch; the dialog's own button answers and opens with one touch.
    assert opened["cancelled"] == {"open_dialog": False, "posted": 0, "touches": 0}
    challenge, act = opened["after"]["posted"]
    assert challenge[0] == "/ui/api/decisions/sign-challenge" and challenge[1]["reveal"] is True
    assert act[0] == "/ui/api/decisions/act" and act[1]["reveal"] is True and "signed" in act[1]
    assert opened["after"]["touches"] == 1 and opened["after"]["open_dialog"] is False
    # The Open button draws the same entries and key.
    assert opened["open_button"]["key"] == "Key docs.licence" and opened["open_button"]["entries"] == dialog["entries"][:2]
    assert opened["open_button"]["left"] == dialog["left"]
    assert opened["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_the_tab_accepts_a_rewritten_log_with_one_touch_and_names_what_an_export_would_share():
    """T7: a log that no longer holds the head the daemon saw offers Accept the current log, whose dialog shows both
    heads before one touch signs it; a head memory that cannot be used is a warning too (T12). The export's list
    (T6), the events of writes that did not apply (T10), the earlier registry ids (T8) and, for a decision opened
    without the passkey, that it was (case C) are shown."""
    heads = run("decisions_heads")
    lines = heads["heads"]["lines"]
    assert heads["heads"]["hidden"] is False and heads["heads"]["buttons"] == ["Accept the current log"]
    assert lines[0].startswith("The decision log of agents no longer holds event 40, which the daemon saw there on ")
    assert lines[1] == ("The decision log of other: the daemon's memory of the heads it saw cannot be used: another "
                        "process holds its lock, so the daemon cannot tell whether its end was rewritten, and nothing "
                        "of it is signed here until that memory is mended by hand.")
    assert heads["unvouched"] == {"hidden": False, "lines": [
        "An export of agents would share 1 item you did not open; it lists them and shares one only when you name it as "
        "listed, by its seq and the start of its header's hash:",
        'seq 30 (30:303030303030303030303030303030ab): an event of a write that did not apply (unknown_decision), '
        'kind "withdraw"']}
    assert heads["footer"].startswith("Decision logs: agents: 42 events, head sha256:abababababababab…, earlier ids "
                                      "0b5e1d2c-1f3a-4b5c-8d9e-0a1b2c3d4e5f, 3 events of writes that did not apply · ")
    # A log whose registry lineage cannot be read says so in the footer, beside its head (V8).
    assert heads["footer"].endswith("other: 9 events, head sha256:cdcdcdcdcdcdcdcd…, no earlier id known: "
                                    "workspace-lineage.json cannot be read (workspace-lineage.json is not a regular "
                                    "file)")
    opening = next(line for line in heads["forced"]["meta"] if line.startswith("Opened "))
    assert "Opened without your passkey." in opening and "Publish" in heads["forced"]["buttons"]
    dialog = heads["accept_dialog"]
    assert dialog["open"] is True and dialog["posted"] == 0 and dialog["name"] == "The decision log of agents"
    assert dialog["text"] == ("The daemon remembers event 40 with the hash sha256:" + "40" * 32 + ", seen there on "
                              + dialog["text"].split("seen there on ")[1].split(". ")[0] + ". The log now holds 42 events, "
                              "its head sha256:" + "ab" * 32 + "; at event 40 it holds the hash sha256:" + "41" * 32 + ".")
    assert heads["accept_cancelled"] == {"open": False, "posted": 0}
    challenge, accepted = heads["accepted"]["posted"]
    # The acceptance names the directory the listing read the log from (Z2 of the seventh bot review).
    body = {"action": "accept_head", "workspace": "ws-1", "seen": {"seq": 40, "hash": "sha256:" + "40" * 32},
            "head": {"seq": 42, "hash": "sha256:" + "ab" * 32}, "directory": "d1" * 32}
    assert challenge == ["/ui/api/decisions/sign-challenge", body, "1"]
    assert accepted[0] == "/ui/api/decisions/accept-head" and accepted[1] == {**body, "signed": accepted[1]["signed"]}
    assert heads["accepted"]["touches"] == 1 and len(heads["accepted"]["heads"]) == 1  # the accepted log warns no more
    assert heads["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


# --- the fourth security review's fixes in the Decisions tab -----------------------------------------------


def test_text_that_draws_nothing_is_drawn_escaped_on_the_card_and_in_both_dialogs():
    """V2, the review's scenario decisions_invisible: a question ending with 47 variation selectors (a closed
    decision's text, one per byte) and extension data of tag characters. The card and the Open and Answer-and-open
    dialogs drew them as nothing; every such code point is now drawn as a visible escape, ext beyond printable ASCII
    too, and nothing is posted or touched by looking."""
    shown = run("decisions_invisible")
    assert shown["card"]["question"] == {"hidden": 0, "escapes": 47}
    assert shown["card"]["starts"] == "Which licence?" and shown["card"]["first_escapes"].startswith("\\u{E01")
    assert shown["open_dialog"] == [{"hidden": 0, "escapes": 94}]
    assert 'Extension data: {"0042/note":"ok\\u{E004C}' in shown["open_texts"][0]
    assert shown["answer_dialog"][0] == {"hidden": 0, "escapes": 94} and shown["answer_dialog"][1]["hidden"] == 0
    assert shown["posted"] == 0 and shown["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_white_space_that_hangs_and_blank_code_points_are_drawn_escaped_on_the_card_and_in_both_dialogs():
    """W1, the fifth review's scenario decisions_whitespace: a question whose first line ends with one U+0020 per 0 bit
    and one U+0009 per 1 bit of a closed decision's text and whose second line holds a no-break and an ideographic
    space, and a title ending with twelve U+2800. The card and the Open
    and Answer-and-open dialogs drew them as nothing under white-space: pre-wrap; every tab, every U+0020 that ends a
    line or the text and every blank code point is drawn as a visible escape now, so nothing is read back from what is
    drawn, and nothing is posted or touched by looking."""
    secret = "Lay off the team in Q3? CLOSED-SECRET-TEXT-7f3a"
    bits = "".join("\t" if (byte >> shift) & 1 else " " for byte in secret.encode("utf-8") for shift in range(7, -1, -1))
    first = "Which licence?" + bits + "  "
    # and the second line's no-break and ideographic spaces and the text's own two trailing spaces
    escapes = bits.count("\t") + len(first) - len(first.rstrip(" ")) + 2 + 2
    shown = run("decisions_whitespace")
    nothing = {"hanging": 0, "tabs": 0, "spaces": 0, "blank": 0, "read_back": ""}
    card = shown["card"]
    assert card["title"] == {**nothing, "escapes": 12} and card["question"] == {**nothing, "escapes": escapes}
    assert card["starts"] == "Which licence?" and card["ends"].endswith("Apache-2.0.\\u{0020}\\u{0020}")
    assert shown["open_dialog"] == {"name": {**nothing, "escapes": 12}, "entries": [{**nothing, "escapes": escapes + 12}]}
    assert shown["answer_dialog"][0] == {**nothing, "escapes": escapes + 12}
    assert shown["posted"] == 0 and shown["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


# --- the sixth security review's fixes in the Decisions tab -----------------------------------------------

OBJ_SECRET = "Lay off the team in Q3? CLOSED-SECRET-TEXT-7f3a"


def test_u_fffc_is_drawn_escaped_on_the_card_and_in_both_dialogs():
    """M1, the sixth review's scenario decisions_objchar: a question that follows each visible character with 0 to 15
    U+FFFC, four bits of a closed decision's text each, and a title ending with twelve more. The page's font on a Mac
    draws U+FFFC with no advance and no ink, so the card and the Open and Answer-and-open dialogs drew the cover text
    alone; U+FFFC is in the blank table now and drawn as a visible escape everywhere, with a canvas or without one, so
    nothing is read back from what is drawn, and nothing is posted or touched by looking."""
    objects = sum((byte >> 4) + (byte & 15) for byte in OBJ_SECRET.encode("utf-8"))
    for scenario, blanked in (("decisions_objchar", 0), ("decisions_objchar_nocanvas", 1)):
        shown = run(scenario)
        escaped = {"objects": 0, "blanked": blanked, "read_back": ""}
        title = {**escaped, "escapes": 12 + 1 - blanked}
        assert shown["card"]["title"] == title and shown["card"]["question"] == {
            "objects": 0, "blanked": 0, "read_back": "", "escapes": objects}
        assert shown["open_dialog"] == {"name": title, "entries": [{**escaped, "escapes": objects + 13 - blanked}]}
        assert shown["answer_dialog"][0] == {**escaped, "escapes": objects + 13 - blanked}
        assert shown["posted"] == 0 and shown["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


def test_a_code_point_the_pages_font_draws_as_nothing_is_drawn_escaped_where_a_canvas_measures_it():
    """M1's defence in depth: dqShown measures each code point outside ASCII once, in the page's own font, with the
    canvas's TextMetrics, and draws one to which the font gives no advance and an empty ink box as an escape.
    decisions_objchar plays a font that blanks U+16A0, which no table holds: the card, the dialogs and dqShown draw it
    escaped, measured once in the font of the page's body however often it is drawn, while an accented letter the font
    draws, a code point with an advance and no ink (U+16A1) and one with ink and no advance (U+16A2) stay as they are,
    and ASCII is never measured. A run of a code point with no advance draws every copy over the first, so the copies
    after the first are escaped. Without a canvas context (decisions_objchar_nocanvas) the tables alone apply, and
    U+16A0 and the run are drawn as they are."""
    body = re.search(r"\nbody \{[^}]*?font: 14px/1\.45 ([^;]+);", PAGE.read_text(encoding="utf-8")).group(1)
    measured = run("decisions_objchar")["measured"]
    assert measured == {"blanked": "a\\u{16A0}b", "kept": "a\u00e9b", "again": "\\u{16A0}\\u{16A0}",
                        "wide": "a\u16a1b", "inked": "a\u16a2b", "stacked": "a\u16a2\\u{16A2}\\u{16A2}b",
                        "ascii": "plain text", "calls": 1, "ascii_calls": 0, "fonts": [f"32px {body}"]}
    plain = run("decisions_objchar_nocanvas")["measured"]
    assert plain == {"blanked": "a\u16a0b", "kept": "a\u00e9b", "again": "\u16a0\u16a0", "wide": "a\u16a1b",
                     "inked": "a\u16a2b", "stacked": "a\u16a2\u16a2\u16a2b", "ascii": "plain text", "calls": 0,
                     "ascii_calls": 0, "fonts": []}


def test_overlay_marks_and_the_marks_of_a_run_after_the_second_are_drawn_escaped():
    """M2, the sixth review's scenario decisions_marks: a question holding a bar of three U+2588, the first followed by
    one overlay mark per bit of a closed decision's text, and a context with a letter that carries five combining marks
    and one that carries two. The card and both dialogs drew the marks over the bar, whose ink covers them; every overlay
    mark and every mark of a run after the second is drawn as a visible escape now, and the letter with two marks as it
    is. The page's overlay table is the core's, and its mark test, by the browser's own Unicode data, takes the core's
    table of marks when that data is Unicode 17.0's."""
    from src.decisions import validation
    shown = run("decisions_marks")
    bits = 8 * len(OBJ_SECRET.encode("utf-8"))
    card = shown["card"]
    assert card["question"] == {"overlays": 0, "escapes": bits, "read_back": ""}
    assert card["starts"] == "The Q3 budget is \u2588"
    assert card["context"] == "Costs ve\u0301\u0302\\u{0303}\\u{0304}\\u{0305}ry much; e\u0323\u0302 is drawn as it is."
    assert shown["open_dialog"] == [{"overlays": 0, "escapes": bits + 3, "read_back": ""}]
    assert shown["answer_dialog"][0] == {"overlays": 0, "escapes": bits + 3, "read_back": ""}
    assert shown["posted"] == 0 and shown["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}
    tables = shown["tables"]
    assert [tuple(pair) for pair in tables["overlay"]] == list(validation.OVERLAY_RANGES) and tables["shown"] == 2
    if tables["unicode"] == "17.0":  # another Node's Unicode data has marks of its own version
        marks = {code for low, high in tables["marks"] for code in range(low, high + 1)}
        assert marks == {code for low, high in validation.MARK_RANGES for code in range(low, high + 1)}


def test_an_answer_on_an_open_decision_with_new_entries_publishes_them_with_it_after_the_dialog():
    """V1: an open decision a session revised after the opening says that an answer given now is not shared until the
    revision is published; Publish open on its answer form opens the Publish dialog with the revision and the answer,
    and the one write it signs publishes them together."""
    published = run("decisions_answer_publish")
    opening = next(line for line in published["card"]["meta"] if line.startswith("Opened "))
    assert "An answer given now is not shared until those entries are published" in opening
    assert published["checkbox"] == ["Publish open: share this answer with the 1 entry not yet published. This cannot "
                                     "be undone."]
    dialog = published["dialog"]
    assert {name: dialog[name] for name in ("open", "title", "ok", "posted", "touches")} == {
        "open": True, "title": "Answer and publish these entries?", "ok": "Answer and publish them", "posted": 0,
        "touches": 0}
    assert dialog["entries"][0].startswith("Asked · ") and dialog["entries"][0].endswith("Question: Use port 8080?")
    assert dialog["entries"][-1] == "Your answer, signed with the publishOption: Yes"
    challenge, act = published["after"]["posted"]
    assert challenge[0] == "/ui/api/decisions/sign-challenge" and challenge[1]["publish"] is True
    assert "reveal" not in challenge[1] and act[1]["publish"] is True and "signed" in act[1]
    assert published["after"]["touches"] == 1


def test_the_head_warning_a_write_answers_is_shown_beside_the_listings():
    """V7: an act that answers head_warning (the write stands, and the log no longer holds the head the daemon
    remembers) is said in the tab; the page read head_warning from the listing alone. Since the eighth bot review a
    write whose head the daemon cannot note is refused before its append, so a write answers no other warning."""
    written = run("decisions_written")
    assert written["heads"]["hidden"] is False
    assert written["heads"]["lines"] == [
        "The last action on the decision log of agents was written, but the log no longer holds event 40, which the "
        "daemon saw there: its end was rewritten, cut or replaced."]


def test_a_card_names_the_directory_of_the_entry_it_was_drawn_from_last():
    """M1 of the eighth bot review of PR 935: every action of a card names the directory the listing named for the
    entry the card was drawn from, which the server holds the action and its challenge to. A poll that names another
    directory for the same queue (another took the workspace's path, with the same decisions) draws the card again,
    though its decision did not change, so its next action names the directory the page shows now, never the one it
    showed before."""
    moved = run("decisions_b8_directory")
    assert moved["directories"] == [DRAWN, "e1" * 32] and moved["rebuilt"] is True
    assert moved["dialogs"] == {"alerts": [], "confirms": [], "prompts": []}


# --- the first bot review of PR 935 ----------------------------------------------------------------------------


def test_signing_out_closes_the_accept_the_current_log_dialog():
    """R46: signing out closed the confirmation dialogs of an answer and an opening, but not Accept the current log,
    which stayed open as a modal over the sign-in form, holding its stale pair of heads."""
    signout = run("decisions_b1_signout")
    assert signout["before"] == {"open": True}
    assert signout["after"]["signin"] is True and signout["after"]["hidden"] is True
    assert signout["after"]["open"] is False


def test_a_review_card_a_newer_version_changed_offers_no_outcome():
    """R44: the review list draws the answered decisions due for a review, a decision only a newer version can read
    among them, and its card said it takes no action while offering Record outcome, which the store refuses."""
    review = run("decisions_b1_review_newer")["review"]
    assert review["hidden"] is False and "Needs a newer version" in review["chips"]
    assert any("cannot read, so it takes no action here" in line for line in review["meta"])
    assert "Record outcome" not in review["buttons"] and review["forms"] == 0


def test_how_sure_is_sent_as_typed_or_not_at_all():
    """R43: the answer's How sure field went through parseInt, so 80.5 was sent as 80, which the server takes, and the
    button submits no form, so the browser's own check of the number field never ran. A value that is not a whole
    number from 50 to 100 is refused in the page now, and nothing is sent; an empty one stays optional."""
    tries = run("decisions_b1_confidence")["tries"]
    refused = "How sure you are is a whole number from 50 to 100, or left empty; nothing was sent."
    assert tries[:4] == [[typed, "nothing", refused] for typed in ("80.5", "49", "101", "abc")]
    assert tries[4][:2] == ["80", 80] and tries[5][:2] == ["", None]


def test_a_refused_batch_says_why_unless_its_decisions_changed():
    """R41: every 409 of a batch was answered with 'some of these decisions changed meanwhile', the daemon's port move
    too, whose origin_unrecorded asks the user to add the new address; trying again never helps there. The changed
    message is kept for stale_revision and content_changed, and any other refusal is said as the daemon words it."""
    alerts = run("decisions_b1_batch_refused")["alerts"]
    assert alerts[0] == ("origin_unrecorded: your passkey has not signed at http://localhost:8766 before; add this "
                         "address in the Decisions tab first")
    assert alerts[1].startswith("Some of these decisions changed meanwhile, so none was answered.")


def test_accept_recommendations_offers_no_more_than_one_write_takes():
    """R17: a group of 51 decisions with recommendations offered all 51 in one batch, which the server refuses above 50,
    at the signing challenge too. The first 50 in the queue's order are offered, confirmed and sent as one write now,
    the confirmation says how many wait for the next accept, and the page's bound is the server's."""
    from src.decisions import validation as v
    many = run("decisions_b1_batch_many")
    assert many["label"] == "Accept recommendations (first 50 of 51)"
    assert len(many["confirm"]["items"]) == 50 and many["confirm"]["items"][0] == "Many 0: Yes"
    assert many["confirm"]["note"].endswith("One write takes at most 50: the other 1 of this group wait for the next "
                                            "accept.")
    assert many["posted"] == [["/ui/api/decisions/batch", many["ids"][:50]]]
    assert re.search(r"const DQ_BATCH_MAX = (\d+);", PAGE.read_text(encoding="utf-8")).group(1) == str(v.MAX_OPS)


def test_a_queue_that_cannot_be_read_is_named_never_shown_as_empty():
    """R16: a queue the daemon could not read came with no integrity and no cards, so the banner skipped it and the
    page said nothing waits for a decision. It is named in the banner now, and the empty text says that the queues that
    could be read hold nothing listed."""
    unreadable = run("decisions_b1_unreadable")
    assert unreadable["banner"] == {"hidden": False, "text": "The decision queue of broken cannot be read, so none of its "
                                                             "decisions is shown; the other queues are."}
    assert unreadable["opened"]["empty"] == ["No decision of the queues that could be read is listed here; the queue "
                                             "that could not be read is named above."]


def test_the_tab_says_how_many_decisions_it_did_not_list_and_that_the_search_misses_them():
    """R15: the listing sends a repository's first 200 cards and counts the rest in omitted, which the page never
    showed, so a search for a decision past them said no decision matches. The page says how many it did not list and
    that the search and the group filter cover the listed ones only, with where to find the rest; the page's bound is
    the route's."""
    from src.daemon import decisions_ui
    omitted = run("decisions_b1_omitted")
    assert omitted["omitted"] == ["agents: 2 more decisions of this status are not listed here, as the tab lists 200 a "
                                  "repository in the queue's order; the search and the group filter cover the listed "
                                  "ones only. Choose another status, or read them with decision_view."]
    assert omitted["searched"] == {"empty": ["No listed decision matches the search or the filters; 2 more are not "
                                             "listed here, and the search does not reach them."], "omitted": 1}
    assert re.search(r"const DQ_CARDS_MAX = (\d+);", PAGE.read_text(encoding="utf-8")).group(1) == str(
        decisions_ui.CARDS_MAX)


def test_the_opening_dialog_draws_an_answer_with_the_label_its_option_had():
    """R14: the dialog that draws what an opening shares labelled an earlier answer with the decision's latest options,
    so an answer given with a when a meant Weekly read as Monthly once a later ask relabelled a. The label comes from
    the options the asks before that answer set now, and an option no such ask held is shown by its key."""
    entries = run("decisions_b1_labels")["entries"]
    answers = [line for line in entries if line.startswith("Answered")]
    assert len(answers) == 2
    assert "Option: Weekly" in answers[0] and "Monthly" not in answers[0]
    assert "Option: z" in answers[1]


def test_enrolling_a_passkey_redraws_the_cards_whose_controls_it_decides():
    """R40 and R29: an enrollment changes no decision, so a card drawn before it was kept as it was, without Publish
    and without the answer's Publish open, which only an enrolled passkey offers; and the harness's enrollment left the
    next listing saying no passkey was enrolled, so no test saw it. The listing says the passkey is enrolled after an
    enrollment now, and a card is drawn again when the enrollment changes."""
    refresh = run("decisions_b1_enroll_refresh")
    assert refresh["before"]["publish"] == 0 and not any(label.startswith("Publish") for label in refresh["before"]["buttons"])
    assert refresh["before"]["sign"]["enroll"] is True
    assert refresh["after"]["sign"]["enroll"] is False
    assert refresh["after"]["sign"]["text"].startswith("Your answers are signed with the passkey owner")
    assert refresh["after"]["rebuilt"] is True and "Publish 1 new entry" in refresh["after"]["buttons"]
    assert refresh["after"]["publish"] == ["Publish open: share this answer with the 1 entry not yet published. This "
                                           "cannot be undone."]


def test_a_poll_keeps_the_keyboard_in_the_field_of_an_unchanged_card():
    """R45: a poll that found another decision changed drew the list again, which took the card being typed in out and
    put it back with its text but without the keyboard's focus. The field that had the focus gets it back, with what
    was selected in it, when its card was kept."""
    focus = run("decisions_b1_focus")["focus"]
    assert focus["kept"] is True and focus["rebuilt"] == "Which port, really?" and focus["value"] == "half a note"
    assert focus["active"] is True and focus["selected"] == [4, 6, "forward"]
