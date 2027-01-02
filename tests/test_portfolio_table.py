"""Regression for synchronized viewport scrollbar and compact comment rendering."""
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
JS = ROOT / "steamfolio/web/static/app.js"
CSS = ROOT / "steamfolio/web/static/style.css"


def test_portfolio_comment_and_scrollbar_styles():
    css = CSS.read_text()
    assert ".portfolio-scrollbar {" in css
    bar = css.split(".portfolio-scrollbar {", 1)[1].split("}", 1)[0]
    assert "position: sticky" in bar and "bottom: 0" in bar
    assert '.portfolio-scrollbar input[type="range"]' in css
    template = (ROOT / "steamfolio/web/templates/portfolio.html").read_text()
    assert 'type="range"' in template and 'aria-controls="table"' in template
    preview = css.split("#table .comment-preview {", 1)[1].split("}", 1)[0]
    assert "white-space: nowrap" in preview and "overflow: hidden" in preview and "text-overflow: ellipsis" in preview
    hover = css.split("#table .comment-preview:not(.empty):focus-visible {", 1)[1].split("}", 1)[0]
    assert "white-space: pre-wrap" in hover and "overflow-wrap: anywhere" in hover


def test_portfolio_scrollbar_sync_and_comment_markup():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed to exercise the scrollbar and comment renderer")
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const code = fs.readFileSync(process.argv[1],"utf8");
const start = code.indexOf("  function bindTableScrollbar(wrap, bar)");
const end = code.indexOf("  function portfolioPage()",start);
let resizer, mutation;
const resizeEvents = [];
class FakeResizeObserver {
  constructor(cb) {resizer = cb;}
  observe(el) {resizeEvents.push(["observe",el]);}
  unobserve(el) {resizeEvents.push(["unobserve",el]);}
}
class FakeMutationObserver {
  constructor(cb) {mutation = cb;}
  observe() {}
}
function element(width, scrollWidth) {
  const handlers = {}, classes = new Set();
  return {clientWidth:width, scrollWidth, scrollLeft:0, handlers,
    classList:{add(x){classes.add(x)},contains(x){return classes.has(x)},
      toggle(x,force){force ? classes.add(x) : classes.delete(x)}},
    addEventListener(type,cb){handlers[type]=cb},
    trigger(type){handlers[type]()}};
}
const wrap=element(500,1500), bar=element(498,498);
const slider=element(486,486);
slider.style={setProperty(name,value){this[name]=value}};
slider.value="0";
bar.querySelector=()=>slider;
let table={id:1};
wrap.querySelector=()=>table;
const sandbox={ResizeObserver:FakeResizeObserver,MutationObserver:FakeMutationObserver,
  window:{addEventListener(){}},esc:s=>String(s??"").replaceAll("<","&lt;").replaceAll(">","&gt;")};
vm.runInNewContext(code.slice(start,end)+"\nglobalThis.comments = portfolioComment;",sandbox);
sandbox.bindTableScrollbar(wrap,bar);
assert(wrap.classList.contains("has-mirror-scroll"));
assert(!bar.classList.contains("hidden")); assert.equal(slider.max,"1000");
assert.equal(slider.disabled,false); assert.equal(slider.style["--scroll-thumb"],"162px");
wrap.scrollLeft=450; wrap.trigger("scroll"); assert.equal(slider.value,"450");
slider.value="820"; slider.trigger("input"); assert.equal(wrap.scrollLeft,820);
slider.value="1000"; slider.trigger("input"); assert.equal(wrap.scrollLeft,1000);
slider.value="0"; slider.trigger("input"); assert.equal(wrap.scrollLeft,0);
// After table redraw or column/content reflow, resize the mirrored logical range.
const old=table; table={id:2}; wrap.scrollWidth=1900; mutation();
assert.equal(slider.max,"1400");
assert(resizeEvents.some(([name,el])=>name==="unobserve"&&el===old));
assert(resizeEvents.some(([name,el])=>name==="observe"&&el===table));
// When no horizontal overflow or when another subtab is selected, hide the bar.
// When the viewport grows/shrinks or the portfolio is shown again, restore it.
wrap.scrollWidth=500;resizer();assert(bar.classList.contains("hidden"));
assert(slider.disabled);assert(!wrap.classList.contains("has-mirror-scroll"));
wrap.scrollWidth=1600;wrap.clientWidth=0;resizer();assert(bar.classList.contains("hidden"));
wrap.clientWidth=700;bar.clientWidth=698;resizer();assert(!bar.classList.contains("hidden"));
assert.equal(slider.max,"900");assert(!slider.disabled);
slider.value="900";slider.trigger("input");assert.equal(wrap.scrollLeft,900);
// Full text remains in the markup for hover, including line breaks and escaped characters.
const long="a".repeat(300)+"\n<comment>";
const normal=sandbox.comments(long,true);
assert(normal.includes("comment-preview comment-edit") && normal.includes("a".repeat(300)));
assert(normal.includes("\n&lt;comment&gt;"));assert(!normal.includes("<comment>"));
const grouped=sandbox.comments(long,false);
assert(grouped.includes('class="comment-preview"') && !grouped.includes("comment-edit"));
assert(sandbox.comments("",true).includes("empty"));assert.equal(sandbox.comments("",false),"");
assert(code.includes("portfolioComment(r.comment, !collapse.checked)"));
assert(code.includes("td.innerHTML = portfolioComment(r.comment)"));
"""
    subprocess.run([node, "-e", script, str(JS)], check=True)


def test_money_display_rounds_to_two_decimal_places():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed to exercise the money formatter")
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const start = code.indexOf("  const num = ");
const end = code.indexOf("  // Плитки сводки", start);
assert(start >= 0 && end > start);
const sandbox = {SIGN: {RUB: "₽", CNY: "¥"}};
vm.runInNewContext(code.slice(start, end) + "\nglobalThis.formatMoney = money;", sandbox);
const money = sandbox.formatMoney;
assert.equal(money(0.6667, "USD"), "$0,67");
assert.equal(money(0.6, "USD"), "$0,60");
assert.equal(money(0.004, "USD"), "$0,00");
assert.equal(money(0.665, "USD"), "$0,67");
assert.equal(money(12.3456, "USD"), "$12,35");
assert.equal(money(-0.6667, "USD"), "−$0,67");
assert.equal(money(0.6667, "RUB"), "0,67 ₽");
assert.equal(money(0, "CNY"), "0,00 ¥");
assert.equal(money(null, "USD"), "—");
"""
    subprocess.run([node, "-e", script, str(JS)], check=True)
