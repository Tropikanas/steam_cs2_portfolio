"""Regression for common modal dismissal, using the actual JavaScript event handler."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_modal_backdrop_dismissal():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed to exercise the modal event handler")
    js = Path(__file__).parents[1] / "steamfolio/web/static/app.js"
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const start = code.indexOf("  function bindBackdropDismiss(dlg)");
const end = code.indexOf("\n  function field(", start);
assert(start >= 0 && end > start);
// Both forms (including confirmation dialogs) and account management use the same helper.
assert.equal((code.match(/bindBackdropDismiss\(dlg\);/g) || []).length, 2);
const sandbox = {};
vm.runInNewContext(code.slice(start, end), sandbox);
function fixture() {
  const handlers = {};
  const dlg = {
    open: true, closes: 0,
    getBoundingClientRect() { return { left: 100, right: 400, top: 100, bottom: 400 }; },
    addEventListener(type, cb) { handlers[type] = cb; },
    close() { this.open = false; this.closes++; },
  };
  sandbox.bindBackdropDismiss(dlg);
  const event = (type, x, y, target = dlg, button = 0) =>
    handlers[type]({ target, clientX: x, clientY: y, button });
  return { dlg, event };
}
let { dlg, event } = fixture();
// Click inside the dialog chrome or on a child: not a dismissal.
event("pointerdown", 150, 150); event("click", 150, 150);
event("pointerdown", 200, 200, {}); event("click", 200, 200, {});
assert.equal(dlg.closes, 0);
// A drag starting inside then releasing over the backdrop does not close it.
event("pointerdown", 150, 150); event("click", 50, 50);
assert.equal(dlg.closes, 0);
// A drag from outside to inside also does not close.
event("pointerdown", 50, 50); event("click", 150, 150);
assert.equal(dlg.closes, 0);
// Cancelled pointer and right mouse button don't dismiss.
event("pointerdown", 50, 50); event("pointercancel", 50, 50); event("click", 50, 50);
event("pointerdown", 50, 50, dlg, 2); event("click", 50, 50, dlg, 2);
assert.equal(dlg.closes, 0);
// A genuine click on the backdrop closes once without submitting anything.
event("pointerdown", 50, 50); event("click", 50, 50);
assert.equal(dlg.closes, 1);
assert.equal(dlg.open, false);
// Independent/nested dialog gets its own state; no global event listener closes others.
const second = fixture();
second.event("pointerdown", 450, 200); second.event("click", 450, 200);
assert.equal(second.dlg.closes, 1);
"""
    subprocess.run([node, "-e", script, str(js)], check=True)
