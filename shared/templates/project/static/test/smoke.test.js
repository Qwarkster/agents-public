import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");

test("page has a title and a main landmark", () => {
  assert.match(html, /<title>[^<]+<\/title>/);
  assert.match(html, /<main>/);
});

test("page loads its stylesheet and script", () => {
  assert.match(html, /assets\/style\.css/);
  assert.match(html, /assets\/app\.js/);
});
