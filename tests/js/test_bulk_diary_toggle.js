// Regression test for the Monthly Diary "+ 2nd duty" toggle.
//
// The inline script in app/templates/diary/bulk.html must parse and wire up
// the toggle/remove buttons. A stray extra ")" in the copy-to-clipboard block
// used to make the whole script fail to parse, leaving the toggle dead.
//
// Run with: node tests/js/test_bulk_diary_toggle.js  (or npm run test:js)

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const template = fs.readFileSync(
    path.join(__dirname, "..", "..", "app", "templates", "diary", "bulk.html"),
    "utf8",
);

function test(name, fn) {
    try {
        fn();
        console.log("ok - " + name);
    } catch (err) {
        console.error("not ok - " + name);
        console.error(err && err.stack ? err.stack : err);
        process.exitCode = 1;
    }
}

function extractInlineScript() {
    const match = template.match(/<script>([\s\S]*?)<\/script>/);
    assert(match, "bulk.html must contain an inline script block");
    return match[1];
}

function makeField() {
    return { value: "", disabled: false, textContent: "" };
}

function mountToggle() {
    const fields = [makeField(), makeField(), makeField(), makeField(), makeField()];
    const row = {
        hidden: true,
        querySelectorAll(selector) {
            if (selector === "select, input" || selector === "select" || selector === "input") {
                return fields;
            }
            return [];
        },
    };

    const toggle = {
        textContent: "+ 2nd duty",
        attrs: { "data-duty-toggle": "1" },
        listeners: {},
        setAttribute(key, value) {
            this.attrs[key] = value;
        },
        getAttribute(key) {
            return this.attrs[key] !== undefined ? this.attrs[key] : null;
        },
        addEventListener(event, handler) {
            this.listeners[event] = handler;
        },
    };

    const removeBtn = {
        attrs: { "data-duty-remove": "1" },
        listeners: {},
        getAttribute(key) {
            return this.attrs[key] !== undefined ? this.attrs[key] : null;
        },
        addEventListener(event, handler) {
            this.listeners[event] = handler;
        },
    };

    const document = {
        getElementById(id) {
            return id === "duty2-1" ? row : null;
        },
        querySelector(selector) {
            return selector.indexOf("[data-duty-toggle") === 0 ? toggle : null;
        },
        querySelectorAll(selector) {
            if (selector === "[data-duty-toggle]") return [toggle];
            if (selector === "[data-duty-remove]") return [removeBtn];
            return [];
        },
    };

    vm.runInContext(extractInlineScript(), vm.createContext({ document, console }));

    return { row, fields, toggle, removeBtn };
}

test("inline script parses", function () {
    // new vm.Script throws a SyntaxError if the script does not parse.
    assert.doesNotThrow(function () {
        new vm.Script(extractInlineScript());
    });
});

test("clicking + 2nd duty reveals the row and enables its fields", function () {
    const { row, fields, toggle } = mountToggle();

    assert.strictEqual(row.hidden, true);
    assert.strictEqual(toggle.textContent, "+ 2nd duty");

    toggle.listeners.click();

    assert.strictEqual(row.hidden, false);
    assert.strictEqual(toggle.textContent, "− 2nd duty");
    assert.strictEqual(toggle.attrs["aria-expanded"], "true");
    fields.forEach(function (field) {
        assert.strictEqual(field.disabled, false);
    });
});

test("clicking again collapses the row without clearing it", function () {
    const { row, fields, toggle } = mountToggle();

    toggle.listeners.click();
    toggle.listeners.click();

    assert.strictEqual(row.hidden, true);
    assert.strictEqual(toggle.textContent, "+ 2nd duty");
    assert.strictEqual(toggle.attrs["aria-expanded"], "false");
    fields.forEach(function (field) {
        assert.strictEqual(field.disabled, false);
    });
});

test("Remove blanks and disables the second-duty fields", function () {
    const { row, fields, removeBtn } = mountToggle();

    fields[0].value = "vvip";
    fields[1].value = "Hall";
    removeBtn.listeners.click();

    assert.strictEqual(row.hidden, true);
    fields.forEach(function (field) {
        assert.strictEqual(field.value, "");
        assert.strictEqual(field.disabled, true);
    });
});