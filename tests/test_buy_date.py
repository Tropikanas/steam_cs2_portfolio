"""Regression for purchase date fast entry, exercising actual JS key and click handlers."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_purchase_form_empty_quantity_and_full_date_input():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed to exercise the date input")
    js = Path(__file__).parents[1] / "steamfolio/web/static/app.js"
    script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const code = fs.readFileSync(process.argv[1], "utf8");

// Minimal DOM for the actual date editor: track text, selection, events and native ISO value.
class Element {
  constructor() {
    this.dataset = {}; this.handlers = {}; this.attributes = new Map();
    this.classList = { add() {} };
  }
  addEventListener(type, cb) {(this.handlers[type] ??= []).push(cb)}
  dispatchEvent(e) {for (const cb of this.handlers[e.type] || []) cb(e); return true;}
  trigger(type, extra = {}) {const e = {type, preventDefault() {}, ...extra}; this.dispatchEvent(e);}
  setAttribute(k,v) {this.attributes.set(k,v)}
  getAttribute(k) {return this.attributes.get(k) ?? null}
  hasAttribute(k) {return this.attributes.has(k)}
  replaceWith() {}
  append() {}
}
class Input extends Element {
  constructor() {super(); this._value = ""; this.selectionStart = this.selectionEnd = 0;}
  get value() {return this._value;}
  set value(v) {this._value = String(v); this.selectionStart = this.selectionEnd = this._value.length;}
  setSelectionRange(start,end) {this.selectionStart=start;this.selectionEnd=end;}
  select() {this.setSelectionRange(0,this.value.length);}
  focus() {document.activeElement=this; this.trigger("focus");}
  setCustomValidity(s) {this.validationMessage=s;}
  getBoundingClientRect() {return {left:20};}
}
const document = {createElement: tag => tag === "input" ? new Input() : new Element(), activeElement:null};
const sandbox = {document, HTMLInputElement:Input, CALENDAR_ICON:"", Event:class {constructor(type){this.type=type}},
    CustomEvent:class {constructor(type){this.type=type}}, getComputedStyle:()=>({paddingLeft:"6px"}),
    setTimeout: fn=>fn(), Date};
const start = code.indexOf("  const DATE_BLANKS =");
const end = code.indexOf("  const todayIso =",start);
vm.runInNewContext(code.slice(start,end),sandbox);
function fixture(whole = true, initial = "2026-12-30") {
  const native = new Input(); native.value = initial; native.required = true; native.max = "2026-12-30";
  if (whole) native.setAttribute("data-whole-date","");
  const text = sandbox.enhanceDate(native);
  function click(pos, x=150) {
    text.trigger("mousedown"); document.activeElement=text; text.trigger("focus");
    text.setSelectionRange(pos,pos); text.trigger("mouseup",{clientX:x});
  }
  function type(s) {for (const key of s) text.trigger("keydown",{key});}
  return {native,text,click,type};
}
let f = fixture();
f.click(f.text.value.length);
assert.equal(f.text.selectionStart, 0); assert.equal(f.text.selectionEnd, f.text.value.length);
f.type("11122020");
assert.equal(f.text.value,"11.12.2020"); assert.equal(f.native.value,"2020-12-11");
assert.equal(f.text.validationMessage,"");
// Clicking inside the month still selects only the month.
f.click(4,45); assert.deepEqual([f.text.selectionStart,f.text.selectionEnd],[3,5]);
f.type("09"); assert.equal(f.text.value,"11.09.2020");
// Left padding, empty date and keyboard select-all support the same quick entry.
f.click(0,22); assert.equal(f.text.selectionEnd,f.text.value.length);
f.type("01022021"); assert.equal(f.native.value,"2021-02-01");
f.click(f.text.value.length); f.text.trigger("keydown",{key:"Backspace"});
assert.equal(f.native.value,""); assert.equal(f.text.value,"дд.мм.гггг");
f.type("29022024"); assert.equal(f.native.value,"2024-02-29");
f.click(f.text.value.length); f.text.trigger("paste",{clipboardData:{getData:()=> "11122020"}});
assert.equal(f.native.value,"2020-12-11");
// Invalid dates do not silently become valid or retain the prior hidden date.
f.click(f.text.value.length); f.type("31022020");
assert.equal(f.native.value,""); assert.notEqual(f.text.validationMessage,"");
f = fixture(false);
f.click(f.text.value.length); assert.deepEqual([f.text.selectionStart,f.text.selectionEnd],[6,10]);
// Buy form layout: only the requested quantity default and purchase date are changed.
let captured;
const buyStart = code.indexOf("    function buyForm()");
const buyEnd = code.indexOf("    const rowLabel",buyStart);
const layoutScope = {openForm: opts=>{captured=opts}, marketFields:()=>[],
  currencyOptions:()=>[], accountOptions:()=>[], store:{get:(_k,d)=>d}, today:()=>"2026-12-30", fxField:{}};
vm.runInNewContext(code.slice(buyStart,buyEnd)+"\nbuyForm()",layoutScope);
const fields = captured.layout.flat();
const qty = fields.find(f=>f.name==="quantity"), date=fields.find(f=>f.name==="date");
assert.equal(qty.value,undefined);
assert.equal(qty.type,"number"); assert(qty.attrs.includes('min="1"')); assert(date.attrs.includes("data-whole-date"));
assert.equal(date.value,"2026-12-30");
// New order uses the same blank required quantity, not a prefilled 1.
const orderStart = code.indexOf("    function orderForm()");
const orderEnd = code.indexOf("    function fillForm",orderStart);
vm.runInNewContext(code.slice(orderStart,orderEnd)+"\norderForm()",layoutScope);
assert.equal(captured.title,"Новый ордер");
const orderQuantity = captured.layout.flat().find(f=>f.name==="quantity");
assert.equal(orderQuantity.value,undefined);
assert.equal(orderQuantity.required,undefined); // field() requires it by default
assert.equal(orderQuantity.type,"number");
assert(orderQuantity.attrs.includes('min="1"') && orderQuantity.attrs.includes('step="1"'));
const orderDate = captured.layout.flat().find(f=>f.name==="date");
assert.equal(orderDate.label,"Дата размещения ордера");
assert.equal(orderDate.type,"date");
assert.equal(orderDate.value,undefined);
assert.equal(orderDate.required,false);
assert(orderDate.attrs.includes('data-whole-date') && orderDate.attrs.includes('data-allow-empty-date') && orderDate.attrs.includes('max='));
// The date column is directly between market quote and account and renders the stored date.
const ordersPageStart = code.indexOf("  function ordersPage(ids)");
const colsStart = code.indexOf("    const columns = [",ordersPageStart);
const colsEnd = code.indexOf("\n    ];",colsStart) + "\n    ];".length;
const columnsScope = {accountNames:()=>[], date:s=>s ? s.split("-").reverse().join(".") : "—"};
const columns = vm.runInNewContext(code.slice(colsStart,colsEnd)+"\ncolumns",columnsScope);
const idx = columns.findIndex(c=>c.id==="placed_on");
assert.equal(columns[idx-1].id,"market");
assert.equal(columns[idx+1].id,"account");
assert.equal(columns[idx].filter,"date");
assert.equal(columns[idx].html({placed_on:"2020-12-11"}),"11.12.2020");
assert.equal(columns[idx].html({placed_on:null}),"—");
// Date cell delegates to the existing order editor and saves ONLY the selected date.
let boundField;
columnsScope.bindOrderEdit = (_td,_r,field)=>{boundField=field};
columns[idx].bind({},{});
assert.equal(boundField,"placed_on");
const editStart = code.indexOf("    const orderValue",ordersPageStart);
const editEnd = code.indexOf("    async function reload()",editStart);
const calls = [];
const orderRow = {order_id:12,placed_on:"2020-12-11",price:80,quantity:3,comment:"keep"};
const td = {replaceChildren(el){this.control=el}};
const editorScope = {document, enhanceDate:sandbox.enhanceDate, today:()=>"2026-12-30",
  setTimeout: fn=>fn(), api:async (method,url,body)=>calls.push({method,url,body}),
  reload:async()=>{}, toast:()=>{}, table:{render(){}} , td, r:orderRow};
vm.runInNewContext(code.slice(editStart,editEnd),editorScope);
const runEdit = ()=>editorScope.editOrderCell(td,orderRow,"placed_on");
runEdit();
let edited = td.control._dateText;
assert.equal(td.control.type,"date");
assert.equal(edited.value,"11.12.2020");
assert.equal(edited.selectionStart,0); assert.equal(edited.selectionEnd,10);
for (const key of "01022021") edited.trigger("keydown",{key});
edited.trigger("keydown",{key:"Enter"});
assert.equal(calls.length,1);
assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),{method:"POST",url:"/api/orders/12/date",body:{date:"2021-02-01"}});
// Escape cancels and leaving the cell saves valid changes, likewise without any other fields.
runEdit(); edited=td.control._dateText;
for (const key of "02032021") edited.trigger("keydown",{key});
edited.trigger("keydown",{key:"Escape"});
assert.equal(calls.length,1);
runEdit(); edited=td.control._dateText;
for (const key of "05042021") edited.trigger("keydown",{key});
document.activeElement=null; edited.trigger("blur");
assert.equal(calls.length,2);
assert.equal(calls[1].body.date,"2021-04-05");
// Delete, direct dash and pasted dash all explicitly clear an optional date.
for (const key of ["Delete","-","—"]) {
  runEdit(); edited=td.control._dateText;
  edited.trigger("keydown",{key});
  assert.equal(td.control.value,"");
  edited.trigger("keydown",{key:"Enter"});
  assert.equal(calls[calls.length-1].body.date,null);
}
runEdit(); edited=td.control._dateText;
edited.trigger("paste",{clipboardData:{getData:()=> "—"}});
document.activeElement=null; edited.trigger("blur");
assert.equal(calls[calls.length-1].body.date,null);
const priorCalls=calls.length;
// Do not silently erase the old date on incomplete or invalid entry.
runEdit(); edited=td.control._dateText;
for (const key of "31022020") edited.trigger("keydown",{key});
edited.trigger("keydown",{key:"Enter"});
assert.equal(calls.length,priorCalls);
// Unknown date can be edited to a known one.
orderRow.placed_on=null;
runEdit(); edited=td.control._dateText;
for (const key of "11122020") edited.trigger("keydown",{key});
edited.trigger("keydown",{key:"Enter"});
assert.equal(calls[calls.length-1].body.date,"2020-12-11");
// The actual form sends null, not an ISO date or empty string, if date is untouched.
let submitted;
layoutScope.api=async (method,url,body)=>{submitted=body};
layoutScope.remember=()=>{};layoutScope.toast=()=>{};layoutScope.reload=async()=>{};
captured.onSubmit({item:"Case",quantity:"2",price:"80",currency:"RUB",account_id:"1",date:""});
assert.equal(submitted.date,null);
assert.equal(submitted.quantity,2);




"""
    subprocess.run([node, "-e", script, str(js)], check=True)
